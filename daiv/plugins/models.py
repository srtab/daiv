from __future__ import annotations

from typing import TYPE_CHECKING, Any, ClassVar

from django.conf import settings
from django.db import models
from django.shortcuts import get_object_or_404
from django.utils.functional import cached_property
from django.utils.translation import gettext_lazy as _

from django_extensions.db.models import CreationDateTimeField, TimeStampedModel

from plugins.manifest import PLUGIN_NAME_MAX_LENGTH, Manifest
from plugins.sources import GitSource

if TYPE_CHECKING:
    from django.db.models import QuerySet

    from accounts.models import User


class PluginManager(models.Manager["Plugin"]):
    def owned_by(self, user: User) -> QuerySet[Plugin]:
        return self.filter(user=user).select_related("active_version")

    def owned_get(self, user: User, pk: int) -> Plugin:
        """``user``'s plugin ``pk``; another person's answers as not found, so nobody can probe for it."""
        return get_object_or_404(self.owned_by(user), pk=pk)


class Plugin(TimeStampedModel):
    """A plugin one person installed. Its source is what they typed at install; its content is ``active_version``'s."""

    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="plugins")
    name = models.CharField(_("name"), max_length=PLUGIN_NAME_MAX_LENGTH)
    url = models.TextField(_("repository URL"))
    ref = models.TextField(_("branch, tag or commit"), blank=True, default="")
    subdirectory = models.TextField(_("subdirectory"), blank=True, default="")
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
    def source(self) -> GitSource:
        return GitSource(url=self.url, ref=self.ref, subdirectory=self.subdirectory)


class PluginVersion(models.Model):
    """One version of a plugin's content, identified by the digests of its archive and of its manifest."""

    plugin = models.ForeignKey(Plugin, on_delete=models.CASCADE, related_name="versions")
    commit = models.CharField(_("commit"), max_length=64)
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
        return self.label

    def save(self, *args: Any, **kwargs: Any) -> None:
        if not self._state.adding:
            raise TypeError("A stored plugin version is immutable")
        super().save(*args, **kwargs)

    @cached_property
    def manifest(self) -> Manifest:
        return Manifest.from_dict(self.manifest_data)

    @property
    def label(self) -> str:
        return self.manifest.label(self.commit)
