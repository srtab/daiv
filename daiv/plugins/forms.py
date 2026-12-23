from __future__ import annotations

from typing import Any, Self

from django import forms
from django.db import models
from django.utils.translation import gettext_lazy as _
from django.utils.translation import pgettext_lazy

from codebase.clients.addresses import PlatformAddresses
from plugins.sources import ArchiveSource, GitSource


class SourceKind(models.TextChoices):
    GIT = "git", _("Git repository")
    ARCHIVE = "archive", pgettext_lazy("noun", "Archive")


class PluginSourceForm(forms.Form):
    """Where a plugin lives. It only checks each field's shape; :meth:`GitSource.parse` and
    :meth:`ArchiveSource.parse` refuse what DAIV can't fetch."""

    NOT_A_URL = _("Enter an https, ssh or git@host:path URL.")
    NOT_HTTPS = _("An archive URL starts with https://.")
    NOT_A_SHA256 = _("A SHA-256 is 64 hexadecimal characters.")

    kind = forms.ChoiceField(label=_("Source"), choices=SourceKind.choices, initial=SourceKind.GIT, required=False)
    url = forms.CharField(
        label=_("Repository URL"),
        max_length=2048,
        required=False,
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
    archive_url = forms.CharField(
        label=_("Archive URL"),
        max_length=2048,
        required=False,
        widget=forms.TextInput(attrs={"placeholder": "https://example.com/plugin.tar.gz"}),
    )
    sha256 = forms.CharField(label=_("SHA-256"), max_length=255, required=False)

    @classmethod
    def of(cls, source: GitSource | ArchiveSource) -> Self:
        """The form filled in with ``source``."""
        if isinstance(source, ArchiveSource):
            return cls(initial={"kind": SourceKind.ARCHIVE, "archive_url": source.url, "sha256": source.sha256})
        return cls(initial={"kind": SourceKind.GIT, **source.as_dict()})

    def clean(self) -> dict[str, Any]:
        data = self.cleaned_data
        if data.get("kind") == SourceKind.ARCHIVE:
            checks = {
                "archive_url": (ArchiveSource.is_url, self.NOT_HTTPS),
                "sha256": (ArchiveSource.is_sha256, self.NOT_A_SHA256),
            }
        else:
            checks = {"url": (GitSource.is_url, self.NOT_A_URL)}
        for name, (is_valid, message) in checks.items():
            if name in data and not is_valid(data[name]):
                self.add_error(name, message)
        return data

    def source(self) -> GitSource | ArchiveSource:
        """The source of a valid form. Raises :class:`plugins.reasons.PluginRefusedError` for one DAIV can't fetch."""
        data = self.cleaned_data
        if data["kind"] == SourceKind.ARCHIVE:
            return ArchiveSource.parse(data["archive_url"], data["sha256"])
        return GitSource.parse(data["url"], data["ref"], data["subdirectory"], platform=PlatformAddresses.connected())
