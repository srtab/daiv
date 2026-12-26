from __future__ import annotations

from typing import Any, Self

from django import forms
from django.db import models
from django.utils.translation import gettext_lazy as _
from django.utils.translation import pgettext_lazy

from codebase.clients.addresses import PlatformAddresses
from plugins.models import PluginScope
from plugins.sources import ArchiveSource, GitSource


class SourceKind(models.TextChoices):
    GIT = "git", _("Git repository")
    ARCHIVE = "archive", pgettext_lazy("noun", "Archive")


class PluginSourceForm(forms.Form):
    """Where a plugin lives and, for an admin, who it is for. It only checks each field's shape;
    :meth:`GitSource.parse` and :meth:`ArchiveSource.parse` refuse what DAIV can't fetch.

    Args:
        for_admin: Whether to ask who the plugin is for. A member's is always theirs.
    """

    NO_SCOPE = _("Choose who it’s for.")

    NOT_A_URL = _("Enter an https, ssh or git@host:path URL.")
    NOT_HTTPS = _("An archive URL starts with https://.")
    NOT_A_SHA256 = _("A SHA-256 is 64 hexadecimal characters.")

    scope = forms.ChoiceField(
        label=_("Who it’s for"),
        choices=PluginScope.choices,
        error_messages={"required": NO_SCOPE, "invalid_choice": NO_SCOPE},
    )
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

    def __init__(self, *args: Any, for_admin: bool, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        if not for_admin:
            del self.fields["scope"]

    @classmethod
    def of(cls, source: GitSource | ArchiveSource, scope: PluginScope | None, *, for_admin: bool) -> Self:
        """The form filled in with ``source`` and ``scope``, which is ``None`` when nobody chose one yet."""
        if isinstance(source, ArchiveSource):
            fields = {"kind": SourceKind.ARCHIVE, "archive_url": source.url, "sha256": source.sha256}
        else:
            fields = {"kind": SourceKind.GIT, **source.as_dict()}
        return cls(initial={"scope": scope, **fields}, for_admin=for_admin)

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

    def chosen_scope(self) -> PluginScope:
        """Who the plugin of a cleaned form is for: a member's, or one with no valid choice, is personal."""
        return PluginScope(self.cleaned_data.get("scope", PluginScope.USER))

    def source(self) -> GitSource | ArchiveSource:
        """The source of a valid form. Raises :class:`plugins.reasons.PluginRefusedError` for one DAIV can't fetch."""
        data = self.cleaned_data
        if data["kind"] == SourceKind.ARCHIVE:
            return ArchiveSource.parse(data["archive_url"], data["sha256"])
        return GitSource.parse(data["url"], data["ref"], data["subdirectory"], platform=PlatformAddresses.connected())
