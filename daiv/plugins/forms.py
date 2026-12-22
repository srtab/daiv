from __future__ import annotations

from django import forms
from django.core.exceptions import ValidationError
from django.utils.translation import gettext_lazy as _

from plugins.sources import GitSource


class PluginSourceForm(forms.Form):
    """Where a plugin lives. It only tells a URL from other text; :meth:`GitSource.parse` refuses what DAIV can't
    fetch."""

    NOT_A_URL = _("Enter an https, ssh or git@host:path URL.")

    url = forms.CharField(
        label=_("Repository URL"),
        max_length=2048,
        error_messages={"required": NOT_A_URL},
        widget=forms.TextInput(attrs={"placeholder": "https://github.com/owner/repo"}),
    )
    ref = forms.CharField(
        label=_("Branch, tag or commit"),
        max_length=255,
        required=False,
        widget=forms.TextInput(attrs={"placeholder": _("Default branch")}),
    )
    subdirectory = forms.CharField(
        label=_("Subdirectory"),
        max_length=1024,
        required=False,
        widget=forms.TextInput(attrs={"placeholder": _("Repository root")}),
    )

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        for field in self.fields.values():
            field.widget.attrs |= {"class": "font-mono", "autocomplete": "off", "spellcheck": "false"}

    def clean_url(self) -> str:
        url = self.cleaned_data["url"]
        if not GitSource.is_url(url):
            raise ValidationError(self.NOT_A_URL)
        return url

    def source(self) -> GitSource:
        """The source of a valid form. Raises :class:`plugins.reasons.PluginRefusedError` for one DAIV can't fetch."""
        return GitSource.parse(**self.cleaned_data)
