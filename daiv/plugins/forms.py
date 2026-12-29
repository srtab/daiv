from __future__ import annotations

import re
import unicodedata
from typing import TYPE_CHECKING, Any, Self
from urllib.parse import urlsplit

from django import forms
from django.core.exceptions import ValidationError
from django.db import models
from django.utils.translation import gettext_lazy as _
from django.utils.translation import pgettext_lazy

from codebase.clients.addresses import PlatformAddresses
from plugins.models import PluginScope
from plugins.reasons import Code, PluginRefusedError
from plugins.sources import ArchiveSource, GitSource

if TYPE_CHECKING:
    from collections.abc import Mapping

    from django.forms.boundfield import BoundField

    from plugins.user_config import OptionValues, UserConfig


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


class MarketplaceSourceForm(forms.Form):
    """Where a marketplace lives: a GitHub ``owner/repo``, as in Claude Code, or a git URL."""

    NOT_A_SOURCE = _("Enter a GitHub owner/repo, or an https, ssh or git@host:path URL.")
    NOT_GIT = _(
        "Use a git repository. DAIV doesn’t add marketplaces from a marketplace.json URL, an archive or a local path."
    )
    _GITHUB = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]*/(?!\.{1,2}$)[A-Za-z0-9._-]+")
    _LOCAL_PATH = re.compile(r"[./~\\]|[A-Za-z]:[/\\]|file:", re.IGNORECASE)

    repository = forms.CharField(
        label=_("Repository"),
        max_length=2048,
        error_messages={"required": NOT_A_SOURCE},
        widget=forms.TextInput(attrs={"placeholder": _("owner/repo or https://…")}),
    )
    ref = forms.CharField(
        label=_("Branch, tag or commit"),
        max_length=255,
        required=False,
        widget=forms.TextInput(attrs={"placeholder": _("Default branch")}),
    )

    def clean_repository(self) -> str:
        """The repository's URL. One with a credential passes, for :meth:`source` to refuse."""
        text = self.cleaned_data["repository"]
        if self._GITHUB.fullmatch(text):
            return f"https://github.com/{text.removesuffix('.git')}.git"
        if self._LOCAL_PATH.match(text):
            raise ValidationError(self.NOT_GIT)
        if not GitSource.is_url(text):
            raise ValidationError(self.NOT_A_SOURCE)
        if self._names_a_file(text):
            raise ValidationError(self.NOT_GIT)
        try:
            GitSource.parse(text, platform=PlatformAddresses.connected())
        except PluginRefusedError as refused:
            if refused.reason.code == Code.UNSUPPORTED_SOURCE:
                is_http = text.lower().startswith("http://")
                raise ValidationError(self.NOT_A_SOURCE if is_http else self.NOT_GIT) from None
        return text

    @staticmethod
    def _names_a_file(url: str) -> bool:
        try:
            path = urlsplit(url).path.rstrip("/")
        except ValueError:
            return False
        return path.lower().endswith(".json") or ArchiveSource.is_archive(path)

    def source(self) -> GitSource:
        """The source of a valid form. Raises :class:`plugins.reasons.PluginRefusedError` for one DAIV can't fetch."""
        data = self.cleaned_data
        try:
            return GitSource.parse(data["repository"], data["ref"], platform=PlatformAddresses.connected())
        except PluginRefusedError as refused:
            # clean_repository refused every unsupported URL, so only the ref can be unsupported here.
            if refused.reason.code == Code.UNSUPPORTED_SOURCE:
                raise PluginRefusedError(Code.NOT_FOUND) from None
            raise


class PluginOptionsForm(forms.Form):
    """One field per option a plugin declares, empty where its owner entered no value.

    A sensitive option's field never holds its value: left empty, it keeps the one stored.

    Args:
        config: The options with the owner's values.
        form_id: The id of the page's form, which the fields sit outside of.
        needs_values: Whether an empty required option is an error, as at **Install**.
    """

    use_required_attribute = False

    PREFIX = "option"
    SAYS_MISSING = True
    NO_VALUE = _("Enter a value.")
    NOT_A_NUMBER = _("Enter a number.")
    NOT_ONE_LINE = _("Enter it on one line.")
    ENTER_AGAIN = _("Enter it again.")
    MAX_LENGTH = 16 * 1024

    def __init__(
        self, *args: Any, config: UserConfig, form_id: str = "", needs_values: bool = False, **kwargs: Any
    ) -> None:
        super().__init__(*args, prefix=self.PREFIX, **kwargs)
        self.config = config
        self.needs_values = needs_values
        for key, option in config.options.items():
            self.fields[key] = field = self._field(key, option)
            name = self.add_prefix(key)
            field.widget.attrs |= {
                "form": form_id,
                "autocomplete": "off",
                "spellcheck": "false",
                "aria-describedby": f"id_{name}_help id_{name}_error",
            }
            if option.get("sensitive"):
                field.widget.attrs["autocomplete"] = "new-password"
            if option.get("required"):
                field.widget.attrs["aria-required"] = "true"

    def _field(self, key: str, option: Mapping[str, Any]) -> forms.Field:
        is_sensitive = self.config.is_sensitive(key)
        shared: dict[str, Any] = {
            "label": self.config.title(key),
            "help_text": option["description"],
            "required": self.needs_values and key in self.config.missing,
            "error_messages": {"required": self.NO_VALUE},
            "initial": "" if is_sensitive else self.config.entered(key),
        }
        if is_sensitive:
            placeholder = {"placeholder": _("keep existing")} if key in self.config.values else {}
            return forms.CharField(widget=forms.PasswordInput(attrs=placeholder), max_length=self.MAX_LENGTH, **shared)
        default = self.config.default_text(key)
        if option["type"] == "boolean" or option.get("options"):
            choices = [("true", _("Yes")), ("false", _("No"))]
            if names := option.get("options"):
                choices = [(name, name) for name in names]
            labels = dict(choices)
            empty = _("Default: %(value)s") % {"value": labels.get(default, default)} if default else _("Not set")
            return forms.ChoiceField(choices=[("", empty), *choices], **shared)
        widget = forms.Textarea if option.get("multiple") else forms.TextInput
        return forms.CharField(widget=widget(attrs={"placeholder": default}), max_length=self.MAX_LENGTH, **shared)

    def clean(self) -> dict[str, Any]:
        for key, option in self.config.options.items():
            if value := self.cleaned_data.get(key):
                try:
                    self.cleaned_data[key] = self._checked(value, option)
                except ValidationError as error:
                    self.add_error(key, error)
        return self.cleaned_data

    def _checked(self, value: str, option: Mapping[str, Any]) -> str | list[str]:
        if option.get("multiple") and not option.get("sensitive"):
            return [line for line in map(str.strip, value.splitlines()) if line]
        if any(unicodedata.category(char) in ("Cc", "Cs") for char in value):
            raise ValidationError(self.NOT_ONE_LINE)
        if option["type"] == "number":
            self._check_number(value, option)
        return value

    def _check_number(self, value: str, option: Mapping[str, Any]) -> None:
        number = forms.FloatField(
            min_value=option.get("min"), max_value=option.get("max"), error_messages={"invalid": self.NOT_A_NUMBER}
        )
        number.clean(value)

    def values(self) -> OptionValues:
        """What a valid form leaves with the plugin: each value entered, and what was stored for a sensitive option left
        empty and for an option the page didn't send."""
        values: dict[str, str | list[str]] = {}
        for key, option in self.config.options.items():
            keeps_stored = option.get("sensitive") or self.add_prefix(key) not in self.data
            value = self.cleaned_data.get(key) or (self.config.values.get(key) if keeps_stored else None)
            if value:
                values[key] = value
        return values

    def field_errors(self) -> dict[str, str]:
        """The first error of each field that has one, by the field's name on the page, in the page's order."""
        return {self.add_prefix(name): str(self.errors[name][0]) for name in self.fields if name in self.errors}

    def rows(self) -> list[OptionRow]:
        return [OptionRow(self[key], self.config, key, says_missing=self.SAYS_MISSING) for key in self.config.options]


class HeldOptionsForm(PluginOptionsForm):
    """The values a held update misses, on the same page as the active version's options."""

    PREFIX = "held"
    SAYS_MISSING = False


class OptionRow:
    """One option as the review and the plugin page show it.

    Args:
        field: Its form field.
        config: The options with the owner's values.
        key: The option.
        says_missing: Whether a missing value reads as an error before anyone tried to save.
    """

    def __init__(self, field: BoundField, config: UserConfig, key: str, *, says_missing: bool = True) -> None:
        option = config.options[key]
        self.field = field
        self.is_required = bool(option.get("required"))
        self.is_sensitive = config.is_sensitive(key)
        self.is_kept = self.is_sensitive and key in config.values
        self.needs_value = says_missing and key in config.missing

    @property
    def error(self) -> str:
        """What is wrong with it as the page opens: its own error, a secret the page couldn't send back after another
        field's error, or the value it still needs."""
        if self.field.errors:
            return str(self.field.errors[0])
        if self.is_sensitive and self.field.data:
            return str(PluginOptionsForm.ENTER_AGAIN)
        return str(PluginOptionsForm.NO_VALUE) if self.needs_value else ""
