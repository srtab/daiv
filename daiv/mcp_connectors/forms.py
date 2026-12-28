from __future__ import annotations

import re
from urllib.parse import urlsplit

from django import forms
from django.core.validators import validate_slug
from django.utils.translation import gettext
from django.utils.translation import gettext_lazy as _

from automation.agent.mcp.schemas import ToolFilter
from core.ssrf import BlockedAddressError, PublicResolver
from mcp_connectors.constants import MCP_NAME_RE, RESERVED_MCP_NAMES
from mcp_connectors.models import MCPServer

_URL_CHECK_TIMEOUT_SECONDS = 5

# RFC 7230 token grammar for header names.
_HEADER_NAME_RE = re.compile(r"^[A-Za-z0-9!#$%&'*+\-.^_`|~]+\Z")


class MultiValueTextarea(forms.Textarea):
    """Textarea that also accepts multiple submitted values under the same name.

    The form's tool-filter field renders either as this textarea or as a
    checkbox list (server-side discovery, or the client-side Test-connection
    swap). Both POST shapes must validate identically, so this widget reads
    ``getlist()`` when available and hands the field a str or a list.
    """

    def value_from_datadict(self, data, files, name):
        if hasattr(data, "getlist"):
            values = data.getlist(name)
            if len(values) != 1:
                return values
            return values[0]
        return data.get(name)

    def format_value(self, value):
        if isinstance(value, (list, tuple)):
            value = "\n".join(value)
        return super().format_value(value)


class ToolFilterItemsField(forms.Field):
    """Normalises a newline-joined string or a list of values to ``list[str]``.

    No choice validation on purpose: arbitrary tool names are legal by design
    (the free-text path accepts them) and unknown names in an allow-list fail
    closed at runtime.
    """

    def to_python(self, value):
        if not value:
            return []
        if isinstance(value, str):
            return [line.strip() for line in value.splitlines() if line.strip()]
        return [item for item in (str(v).strip() for v in value) if item]


def build_tool_choices(discovered_tools, selected):
    """Build tool-filter checkbox rows for the template.

    ``discovered_tools`` is the list returned by discovery (dicts with
    ``name``/``description`` and an optional tri-state ``read_only``).
    ``selected`` is the currently-selected tool
    names. Returns ``[]`` when nothing was discovered — the caller then renders
    the textarea fail-safe so a transient discovery failure can't wipe a
    persisted allow/block filter. Otherwise: discovered tools first, then any
    selected names not in the discovered list (``available=False``), so a
    renamed/removed tool stays listed and can still be switched.
    """
    if not discovered_tools:
        return []
    selected = list(selected or [])
    selected_set = set(selected)
    rows: list[dict] = []
    seen: set[str] = set()
    for tool in discovered_tools:
        name = tool.get("name")
        if not name or name in seen:
            continue
        seen.add(name)
        rows.append({
            "value": name,
            "name": name,
            "description": tool.get("description") or "",
            # Tri-state MCP readOnlyHint: True (read-only) / False (writable) /
            # None (server left it unannotated — shown as no pill, not "writable").
            "read_only": tool.get("read_only"),
            "checked": name in selected_set,
            "available": True,
        })
    for name in selected:
        if name and name not in seen:
            seen.add(name)
            rows.append({
                "value": name,
                "name": name,
                "description": "",
                "read_only": None,
                "checked": True,
                "available": False,
            })
    return rows


def name_problem(name: str, *, scope: str, user) -> str | None:
    """Why a new server in ``scope`` can't be called ``name``, or None. Shared by the create form and the live name
    check, so it mirrors the DB's conditional UniqueConstraints, which ModelForm validation skips."""
    if not MCP_NAME_RE.match(name):
        return gettext("Use lowercase letters, digits and dashes, starting with a letter or digit.")
    if name in RESERVED_MCP_NAMES:
        return gettext("'%(name)s' is a reserved name and cannot be used.") % {"name": name}
    global_taken = MCPServer.objects.global_servers().filter(name=name).exists()  # ty: ignore[missing-attribute]
    if scope == MCPServer.Visibility.USER and global_taken:
        return gettext("'%(name)s' is already used by a global MCP server. Choose a different name.") % {"name": name}
    if scope == MCPServer.Visibility.GLOBAL:
        duplicate = global_taken
    else:
        duplicate = MCPServer.objects.filter(scope=MCPServer.Visibility.USER, user=user, name=name).exists()
    if duplicate:
        return gettext("An MCP server named '%(name)s' already exists. Choose a different name.") % {"name": name}
    return None


class MCPServerForm(forms.ModelForm):
    """Create/edit an MCP server (global or user-scoped).

    ``scope`` is not a form field: the create view supplies it as a kwarg, and on
    edit it is derived from the immutable instance value. ``user`` owns a new
    personal server; an edit never changes the owner. Tool-filter items always
    use a getlist-aware textarea widget for data handling; the discovered-tool
    checkbox list is rendered by the template from ``build_tool_choices`` context,
    not by swapping this field's widget. On edit, ``name`` is immutable
    (read-only + ``clean_name`` guard).
    """

    _ADDRESS_BLOCKED = "address_blocked"

    tool_filter_items = ToolFilterItemsField(
        required=False,
        widget=MultiValueTextarea(
            attrs={"rows": 4, "placeholder": _("one tool name per line"), "x-model": "fallbackItems"}
        ),
        help_text=_("One tool name per line."),
    )

    class Meta:
        model = MCPServer
        fields = ("name", "description", "transport", "url", "status", "tool_filter_mode")
        widgets = {"description": forms.Textarea(attrs={"rows": 4})}

    def __init__(self, *args, user=None, scope=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.user = user
        if self.instance.pk is not None:
            self.scope = self.instance.scope
            self.fields["tool_filter_items"].initial = list(self.instance.tool_filter_items or [])
            # Name is immutable after creation.
            self.fields["name"].widget.attrs["readonly"] = True
        else:
            if scope not in (MCPServer.Visibility.USER, MCPServer.Visibility.GLOBAL):
                raise ValueError("MCPServerForm requires an explicit scope for creates.")
            self.scope = scope
            # clean_name reports the shape with name_problem's message, as the live name check does.
            name_field = self.fields["name"]
            name_field.validators = [v for v in name_field.validators if v is not validate_slug]

    def clean_name(self):
        name = self.cleaned_data["name"]
        if self.instance.pk is None:
            if problem := name_problem(name, scope=self.scope, user=self.user):
                raise forms.ValidationError(problem)
            return name
        if name != self.instance.name:
            raise forms.ValidationError(
                _("Renaming an existing MCP server is not supported. Delete and re-create instead.")
            )
        if name in RESERVED_MCP_NAMES:
            raise forms.ValidationError(_("'%(name)s' is a reserved name and cannot be used.") % {"name": name})
        return name

    def clean_url(self):
        """A personal server must resolve to addresses DAIV may reach; the client checks again on every connection, as
        DNS can change."""
        url = self.cleaned_data["url"]
        if self.scope == MCPServer.Visibility.USER and "url" in self.changed_data:
            try:
                PublicResolver.resolve(urlsplit(url).hostname or "", timeout=_URL_CHECK_TIMEOUT_SECONDS)
            except BlockedAddressError as exc:
                if exc.internal_allowed:
                    message = _(
                        "Personal MCP servers must use a host that resolves to public or allowed internal addresses "
                        "only; %(host)s does not."
                    )
                else:
                    message = _(
                        "Personal MCP servers must use a host that resolves to public addresses only; "
                        "%(host)s does not."
                    )
                raise forms.ValidationError(message % {"host": exc.host}, code=self._ADDRESS_BLOCKED) from exc
        return url

    @property
    def address_blocked(self) -> bool:
        """Whether DAIV refused the URL's address, for any reason: telling reasons apart would map internal DNS."""
        return self.has_error("url", self._ADDRESS_BLOCKED)

    def clean(self):
        cleaned = super().clean() or {}
        mode = cleaned.get("tool_filter_mode")
        items = cleaned.get("tool_filter_items")
        all_off = _("Switch on at least one tool, or set the server to Disabled.")
        if mode == MCPServer.FilterMode.NONE:
            cleaned["tool_filter_items"] = []
        elif mode and not items:
            if mode == MCPServer.FilterMode.ALLOW:
                message = all_off
            else:
                message = _("At least one item is required when a filter mode other than 'none' is set.")
            self.add_error("tool_filter_items", message)
        elif mode and self._leaves_every_discovered_tool_off(mode, items):  # ty: ignore[invalid-argument-type]
            self.add_error("tool_filter_items", all_off)
        return cleaned

    def _leaves_every_discovered_tool_off(self, mode: str, items: list[str]) -> bool:
        discovered = [tool["name"] for tool in self.instance.discovered_tools or []]
        tool_filter = ToolFilter(mode=mode, items=items)  # ty: ignore[invalid-argument-type]
        return bool(discovered) and not any(tool_filter.allows(name) for name in discovered)

    def save(self, commit: bool = True) -> MCPServer:
        self.instance.tool_filter_items = self.cleaned_data.get("tool_filter_items", [])
        if self.instance.pk is None:
            self.instance.scope = self.scope
            if self.scope == MCPServer.Visibility.USER and self.user is not None:
                self.instance.user = self.user
        return super().save(commit=commit)


class MCPServerHeaderForm(forms.Form):
    name = forms.CharField(max_length=255)
    mode = forms.ChoiceField(choices=MCPServer.HeaderMode.choices)
    # A header value is often a secret; keep browsers from autofilling or offering
    # to save it (applies to every rendered row and the client-added template).
    value = forms.CharField(required=False, max_length=4096, widget=forms.TextInput(attrs={"autocomplete": "off"}))

    def __init__(self, *args, literal_only=False, **kwargs):
        super().__init__(*args, **kwargs)
        if literal_only:
            self.fields["mode"].choices = [(MCPServer.HeaderMode.LITERAL.value, MCPServer.HeaderMode.LITERAL.label)]  # ty: ignore[missing-attribute]
            self.fields["mode"].initial = MCPServer.HeaderMode.LITERAL
        # A stored literal value is blanked on edit (see _existing_headers_for_formset),
        # so an empty box would read as "unset". The per-row ``value_stored`` initial flag
        # advertises that a value is kept — leave blank to preserve it.
        if self.initial.get("value_stored"):
            self.fields["value"].widget.attrs["placeholder"] = _("Keep existing value")

    def has_changed(self):
        # A trailing blank row (user clicked "Add header" then left it empty) is
        # treated as unchanged so the formset skips it instead of failing
        # clean_name. ``mode`` is ignored here: its <select> always submits a
        # value, which would otherwise make every empty row look "changed".
        if self.empty_permitted and not any((self[field].value() or "").strip() for field in ("name", "value")):
            return False
        return super().has_changed()

    def clean_name(self):
        name = (self.cleaned_data.get("name") or "").strip()
        if not name:
            raise forms.ValidationError(_("Header name cannot be empty."))
        if not _HEADER_NAME_RE.match(name):
            raise forms.ValidationError(_("Invalid header name (RFC 7230 token characters only)."))
        return name

    def clean(self):
        cleaned = super().clean() or {}
        mode = cleaned.get("mode")
        value = (cleaned.get("value") or "").strip()
        # An env_ref with an empty value is invalid (no var name). A literal
        # with an empty value is valid: it means "preserve existing on edit"
        # (handled by build_headers_from_formset). On create, the existing
        # is None and the resulting empty literal is dropped from the list.
        if mode == MCPServer.HeaderMode.ENV_REF and not value:
            self.add_error("value", _("Environment variable name is required."))
        return cleaned


MCPServerHeaderFormSet = forms.formset_factory(MCPServerHeaderForm, extra=0, can_delete=True, max_num=50)


def build_headers_from_formset(formset, *, existing: list[dict] | None) -> list[dict]:
    """Build the model's ``headers`` list from a validated formset.

    For literal entries, a blank submitted value means "preserve the
    existing value at this header name" (matching ``sandbox_envs``'s
    secret-preserving form behavior). Entries marked for deletion in the
    formset are dropped.
    """
    existing_by_name = {h["name"]: h for h in (existing or [])}
    out: list[dict] = []
    for form in formset.forms:
        if not form.cleaned_data:
            continue
        if form.cleaned_data.get("DELETE"):
            continue
        name = form.cleaned_data["name"]
        mode = form.cleaned_data["mode"]
        value = (form.cleaned_data.get("value") or "").strip()
        if mode == MCPServer.HeaderMode.LITERAL and not value and name in existing_by_name:
            out.append(existing_by_name[name])
            continue
        if mode == MCPServer.HeaderMode.LITERAL and not value:
            # Empty literal on create — skip (nothing to persist).
            continue
        out.append({"name": name, "mode": mode, "value": value})
    return out
