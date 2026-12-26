from __future__ import annotations

from typing import TYPE_CHECKING, Any, ClassVar, Self

from django.conf import settings
from django.core.exceptions import PermissionDenied
from django.db import models
from django.db.models import Count, Exists, OuterRef, Q
from django.shortcuts import get_object_or_404
from django.utils.functional import cached_property
from django.utils.translation import gettext_lazy as _

from django_extensions.db.models import CreationDateTimeField, TimeStampedModel

from codebase.models import PlatformType
from core.encryption import DecryptionError
from core.models import EncryptedJSONFieldDescriptor, LoadStatus
from plugins.manifest import PLUGIN_NAME_MAX_LENGTH, Manifest
from plugins.platform import RecordedRepository
from plugins.sources import ArchiveSource, GitSource
from plugins.user_config import UserConfig

if TYPE_CHECKING:
    from accounts.models import User


class PluginScope(models.TextChoices):
    """Whose a plugin is: the admins' together, loaded in every run, or one person's, loaded in theirs."""

    GLOBAL = "global", _("Global")
    USER = "user", _("Personal")


class PluginQuerySet(models.QuerySet["Plugin"]):
    def of_owner(self, user: User, scope: PluginScope) -> Self:
        """The plugins of one owner: of the admins as one group for ``GLOBAL``, else ``user``'s own."""
        if scope == PluginScope.GLOBAL:
            return self.filter(scope=scope)
        return self.filter(scope=scope, user=user)

    def visible_to(self, user: User) -> Self:
        """What ``user`` may open: an admin, every plugin; a member, the global ones and their own."""
        return self if user.is_admin else self.filter(Q(scope=PluginScope.GLOBAL) | Q(user=user))

    def namesakes(self, name: str | OuterRef, scope: PluginScope | OuterRef) -> Self:
        """The plugins of the other scope than ``scope`` that are named ``name``."""
        return self.filter(name=name).exclude(scope=scope)

    def with_namesakes(self) -> Self:
        """Annotates ``has_namesake``, which :attr:`Plugin.is_shadowed` and :attr:`Plugin.shadows` read."""
        return self.annotate(has_namesake=Exists(Plugin.objects.namesakes(OuterRef("name"), OuterRef("scope"))))

    def pool_for(self, user_id: int | None) -> Self:
        """The plugins a run ``user_id`` acts for may load, one per name: every global one, then their own that no
        global one shadows, even a disabled one. A run nobody acts for has the global ones only."""
        own = Q(scope=PluginScope.USER, user_id=user_id, has_namesake=False)
        return (
            self
            .with_namesakes()
            .filter(Q(scope=PluginScope.GLOBAL) | own, active_version__isnull=False)
            .exclude(status=LoadStatus.DISABLED)
            .select_related("active_version")
            .order_by("scope", "name")
        )

    def status_counts(self) -> dict[str, int]:
        """How many plugins there are, and how many have each status, by the status's name in lower case."""
        by_status = {status.name.lower(): Count("pk", filter=Q(status=status)) for status in LoadStatus}
        return self.aggregate(total=Count("pk"), **by_status)

    def summary_for(self, user: User) -> dict[str, int]:
        """:meth:`status_counts` as ``user`` reads the list: a plugin of theirs that needs a value counts under
        ``attention``, not its status."""
        counts = self.status_counts() | {"attention": 0}
        owned = self.of_owner(user, PluginScope.USER)
        if user.is_admin:
            owned |= self.of_owner(user, PluginScope.GLOBAL)
        for plugin in owned.with_namesakes().select_related("active_version"):
            if plugin.needs_value and not plugin.is_shadowed:
                counts[LoadStatus(plugin.status).name.lower()] -= 1
                counts["attention"] += 1
        return counts

    def visible_get(self, user: User, pk: int) -> Plugin:
        """Plugin ``pk`` for reading. One ``user`` may not see answers as not found, so nobody can probe for it."""
        plugins = self.visible_to(user).with_namesakes().select_related("user", "installed_by", "active_version")
        return get_object_or_404(plugins, pk=pk)

    def owned_get(self, user: User, pk: int) -> Plugin:
        """Plugin ``pk`` for an owner's action. One ``user`` sees without owning it is refused, not hidden."""
        plugin = self.visible_get(user, pk)
        if not plugin.is_owned_by(user):
            raise PermissionDenied("Only the plugin's owner can change it")
        return plugin

    def install(
        self,
        user: User,
        scope: PluginScope,
        name: str,
        source: GitSource | ArchiveSource,
        repository: RecordedRepository | None,
        status: LoadStatus = LoadStatus.ACTIVE,
    ) -> Plugin:
        """The new plugin ``user`` installs, still without a version. It keeps no query of an archive's URL."""
        recorded = {f"repository_{key}": value for key, value in repository.as_dict().items()} if repository else {}
        who = {"installed_by": user} if scope == PluginScope.GLOBAL else {"user": user}
        return self.create(scope=scope, name=name, status=status, **who, **source.as_record(), **recorded)


class PluginManager(models.Manager.from_queryset(PluginQuerySet)):  # ty: ignore[unsupported-base]
    pass


class Plugin(TimeStampedModel):
    """An installed plugin. Its source is what its installer typed; its content is ``active_version``'s.

    A global plugin belongs to the admins as one group: it has no ``user``, and outlives the admin who installed it.
    """

    scope = models.CharField(_("scope"), max_length=10, choices=PluginScope.choices, default=PluginScope.USER)
    user = models.ForeignKey(  # ty: ignore[deprecated]
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, null=True, blank=True, related_name="plugins"
    )
    installed_by = models.ForeignKey(  # ty: ignore[deprecated]
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="+"
    )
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

    status = models.CharField(_("status"), max_length=10, choices=LoadStatus.choices, default=LoadStatus.ACTIVE)
    _option_values_encrypted = models.TextField(blank=True, null=True, editable=False)  # noqa: DJ001
    option_values = EncryptedJSONFieldDescriptor("option_values")

    objects: ClassVar[PluginManager] = PluginManager()

    class Meta:
        ordering = ["name"]
        verbose_name = _("plugin")
        verbose_name_plural = _("plugins")
        constraints = [
            models.UniqueConstraint(fields=["user", "name"], name="plugin_user_name_unique"),
            models.UniqueConstraint(
                fields=["name"], condition=Q(scope=PluginScope.GLOBAL), name="plugin_global_name_unique"
            ),
            models.CheckConstraint(
                condition=Q(scope=PluginScope.GLOBAL, user__isnull=True)
                | Q(scope=PluginScope.USER, user__isnull=False),
                name="plugin_scope_user_shape",
            ),
            models.CheckConstraint(condition=Q(status__in=LoadStatus.values), name="plugin_status_valid"),
        ]
        indexes = [models.Index(fields=["name", "scope"], name="plugin_name_scope_idx")]

    def __str__(self) -> str:
        return self.name

    def is_owned_by(self, user: User) -> bool:
        """Whether ``user`` may change it: any admin for a global plugin, only its person for a personal one."""
        return user.is_admin if self.scope == PluginScope.GLOBAL else self.user_id == user.pk

    @property
    def is_default(self) -> bool:
        """Whether a run loads it without a switch."""
        return self.status == LoadStatus.ACTIVE

    @property
    def tone(self) -> str:
        return LoadStatus(self.status).tone

    @property
    def installer(self) -> User | None:
        """Who installed it; ``None`` for a global plugin whose admin's account is gone."""
        return self.user or self.installed_by

    @cached_property
    def has_namesake(self) -> bool:
        """Whether a plugin of the other scope has its name; :meth:`PluginQuerySet.with_namesakes` loads it with the
        row."""
        return Plugin.objects.namesakes(self.name, self.scope).exists()

    @property
    def is_shadowed(self) -> bool:
        """Whether it loads nowhere because a global plugin has its name."""
        return self.scope == PluginScope.USER and self.has_namesake

    @property
    def shadows(self) -> bool:
        """Whether it keeps a personal plugin of its name from loading."""
        return self.scope == PluginScope.GLOBAL and self.has_namesake

    @property
    def user_config(self) -> UserConfig:
        """The active version's options with the owner's values.

        Values that can't be decrypted leave every option unset, its default too: the owner is asked for them again,
        and no MCP server is reached with a default they had replaced.
        """
        options = self.active_version.manifest.options
        try:
            return UserConfig(options, self.option_values)
        except DecryptionError:
            return UserConfig({key: {**option, "default": None} for key, option in options.items()})

    @property
    def needs_value(self) -> bool:
        """Whether a required option has no value, so its owner has something to do."""
        return self.active_version is not None and bool(self.user_config.missing)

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
