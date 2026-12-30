"""The model picker as a form field, and which models a form accepts."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from django import forms
from django.utils.translation import gettext_lazy as _

from automation.agent.model_spec import canonical_model_spec, parse_model_spec
from automation.picker.context import AgentPicker
from automation.picker.defaults import AgentDefault
from core.model_choice import VALID_LEVELS

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from django_stubs_ext import StrOrPromise


class AgentPickerWidget(forms.Widget):
    """The model picker as a settings field, which can be left unset. It posts a ``provider:model`` spec under the
    field's name and, with ``paired_thinking_field``, the level under that one, so the form keeps the paired field out
    of its render loop."""

    template_name = "automation/_agent_picker_widget.html"

    def __init__(
        self,
        *,
        paired_thinking_field: str | None = None,
        allow_off: bool = False,
        allow_model_off: bool = False,
        attrs: dict | None = None,
    ):
        super().__init__(attrs)
        self.paired_thinking_field = paired_thinking_field
        self.allow_off = allow_off
        self.allow_model_off = allow_model_off
        # What serves while the field is unset: a model, or a name where no one model does.
        self.default_model: str = ""
        self.default_name: str = ""
        self.unset_label: str = ""
        self.subtitle: StrOrPromise = _("Saved with the rest of this page")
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
            unset_label=self.unset_label,
            recent_models=self.recent_models,
            is_admin=True,
            stale=self.stale,
            field_name_model=name,
            field_name_thinking=self.paired_thinking_field or "",
            with_effort=self.paired_thinking_field is not None,
            allow_off=self.allow_off,
            allow_model_off=self.allow_model_off,
        )
        widget_ctx["subtitle"] = self.subtitle
        widget_ctx["locked"] = bool(merged_attrs.get("disabled"))
        widget_ctx["locked_title"] = merged_attrs.get("title", "")
        return context

    def value_from_datadict(self, data: Mapping[str, Any], files: Mapping[str, Any], name: str) -> str:
        """The picker submits the full ``provider:model`` spec under ``name``."""
        return (data.get(name) or "").strip()

    def id_for_label(self, id_: str) -> str:
        # The model input is hidden: a label's ``for`` on it would mislead autofill and accessibility tools.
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


def thinking_level_error(level: str) -> str | None:
    """Why ``level`` cannot be used; ``None`` when it can, or is empty."""
    if not level or level.lower() in VALID_LEVELS:
        return None
    return _("Unknown thinking level: %(l)s.") % {"l": level.lower()}
