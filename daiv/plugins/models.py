from __future__ import annotations

from typing import TYPE_CHECKING, Any, ClassVar

from django.conf import settings
from django.db import models
from django.shortcuts import get_object_or_404
from django.utils.functional import cached_property
from django.utils.translation import gettext_lazy as _

from django_extensions.db.models import CreationDateTimeField, TimeStampedModel

from codebase.models import PlatformType
from plugins.manifest import PLUGIN_NAME_MAX_LENGTH, Manifest
from plugins.platform import RecordedRepository
from plugins.sources import ArchiveSource, GitSource

if TYPE_CHECKING:
    from django.db.models import QuerySet

    from accounts.models import User


class PluginManager(models.Manager["Plugin"]):
    def owned_by(self, user: User) -> QuerySet[Plugin]:
        return self.filter(user=user).select_related("active_version")

    def owned_get(self, user: User, pk: int) -> Plugin:
        """``user``'s plugin ``pk``; another person's answers as not found, so nobody can probe for it."""
        return get_object_or_404(self.owned_by(user), pk=pk)

    def install(
        self, user: User, name: str, source: GitSource | ArchiveSource, repository: RecordedRepository | None
    ) -> Plugin:
        """``user``'s new plugin, still without a version. It keeps no query of an archive's URL."""
        recorded = {f"repository_{key}": value for key, value in repository.as_dict().items()} if repository else {}
        return self.create(user=user, name=name, **source.as_record(), **recorded)


class Plugin(TimeStampedModel):
    """A plugin one person installed. Its source is what they typed at install; its content is ``active_version``'s."""

    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="plugins")
    name = models.CharField(_("name"), max_length=PLUGIN_NAME_MAX_LENGTH)
    url = models.TextField(_("repository or archive URL"))
    ref = models.TextField(_("branch, tag or commit"), blank=True, default="")
    subdirectory = models.TextField(_("subdirectory"), blank=True, default="")
    sha256 = models.CharField(_("archive SHA-256"), max_length=64, blank=True, default="")
    repository_platform = models.CharField(
        _("platform"), max_length=10, choices=PlatformType.choices, blank=True, default=""
    )
    repository_id = models.CharField(_("platform repository id"), max_length=64, blank=True, default="")
    repository_path = models.TextField(_("platform repository"), blank=True, default="")
    active_version = models.ForeignKey(
        "plugins.PluginVersion", on_delete=models.RESTRICT, null=True, blank=True, related_name="+"
    )

    objects: ClassVar[PluginManager] = PluginManager()

    class Meta:
        ordering = ["name"]
        verbose_name = _("plugin")
        verbose_name_plural = _("plugins")
        constraints = [models.UniqueConstraint(fields=["user", "name"], name="plugin_user_name_unique")]

    def __str__(self) -> str:
        return self.name

    @property
    def source(self) -> GitSource | ArchiveSource:
        if self.sha256:
            return ArchiveSource(url=self.url, sha256=self.sha256)
        return GitSource(url=self.url, ref=self.ref, subdirectory=self.subdirectory)

    @property
    def repository(self) -> RecordedRepository | None:
        """The platform repository DAIV used its own access for, if it did."""
        if not self.repository_id:
            return None
        return RecordedRepository(self.repository_platform, self.repository_id, self.repository_path)


class PluginVersion(models.Model):
    """One version of a plugin's content, identified by the digests of its archive and of its manifest."""

    plugin = models.ForeignKey(Plugin, on_delete=models.CASCADE, related_name="versions")
    commit = models.CharField(_("commit or archive SHA-256"), max_length=64)
    archive_digest = models.CharField(_("archive SHA-384"), max_length=96)
    manifest_digest = models.CharField(_("manifest SHA-384"), max_length=96)
    manifest_data = models.JSONField(_("manifest"))
    created = CreationDateTimeField(_("created"))

    class Meta:
        verbose_name = _("plugin version")
        verbose_name_plural = _("plugin versions")
        constraints = [
            models.UniqueConstraint(
                fields=["plugin", "archive_digest", "manifest_digest"], name="plugin_version_identity_unique"
            )
        ]

    def __str__(self) -> str:
        return self.manifest.label(self.commit)

    def save(self, *args: Any, **kwargs: Any) -> None:
        if not self._state.adding:
            raise TypeError("A stored plugin version is immutable")
        super().save(*args, **kwargs)

    @cached_property
    def manifest(self) -> Manifest:
        return Manifest.from_dict(self.manifest_data)
