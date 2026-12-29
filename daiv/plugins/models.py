from __future__ import annotations

from enum import StrEnum
from typing import TYPE_CHECKING, Any, ClassVar, Self

from django.conf import settings
from django.core.exceptions import PermissionDenied
from django.db import models
from django.db.models import Count, Exists, OuterRef, Prefetch, Q
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.utils.functional import cached_property
from django.utils.translation import gettext
from django.utils.translation import gettext_lazy as _

from django_extensions.db.models import CreationDateTimeField, TimeStampedModel

from codebase.models import PlatformType
from core.encryption import DecryptionError
from core.model_choice import ModelChoice
from core.models import THINKING_OFF, THINKING_OFF_LABEL, EncryptedJSONFieldDescriptor, LoadStatus, ThinkingLevelChoices
from plugins.holds import UpdateHolds
from plugins.manifest import PLUGIN_NAME_MAX_LENGTH, Manifest
from plugins.platform import RecordedRepository
from plugins.reasons import Reason
from plugins.sources import ArchiveSource, GitSource
from plugins.user_config import UserConfig

if TYPE_CHECKING:
    from datetime import datetime

    from accounts.models import User
    from codebase.clients.addresses import PlatformAddresses
    from plugins.user_config import OptionValues


class PluginScope(models.TextChoices):
    """Whose a plugin is: the admins' together, loaded in every run, or one person's, loaded in theirs."""

    GLOBAL = "global", _("Global")
    USER = "user", _("Personal")


class RefreshState(models.TextChoices):
    """How the last refresh of a plugin or a marketplace ended, when its source gave nothing to follow."""

    FAILED = "failed", _("Failed")
    ACCESS_LOST = "access_lost", _("Access lost")
    REPOSITORY_CHANGED = "repository_changed", _("Repository changed")
    HOST_CHANGED = "host_changed", _("Host changed")
    DELISTED = "delisted", _("No longer listed")
    ENTRY_UNUSABLE = "entry_unusable", _("Entry unusable")
    NAME_TAKEN = "name_taken", _("New name taken")
    RENAMED_NOWHERE = "renamed_nowhere", _("Renamed to no listed plugin")


class MarketplaceProblem(StrEnum):
    """Why a plugin's marketplace brings it no updates. It is read from the marketplace, so it is never stored with the
    plugin."""

    REMOVED = "marketplace_removed"
    FAILED = "marketplace_failed"
    STOPPED = "marketplace_stopped"


class Attention(models.TextChoices):
    """What a plugin's owner reads in the list instead of its status, the most pressing first."""

    NEEDS_VALUE = "needs_value", _("Needs a value")
    UPDATE_WAITING = "update_waiting", _("Update waiting")
    REFRESH_FAILED = "refresh_failed", _("Refresh failed")
    NOT_UPDATING = "not_updating", _("Not updating")

    @property
    def tone(self) -> str:
        """The ``_row_state.html`` tone it shows in."""
        return "waiting" if self in (self.NEEDS_VALUE, self.UPDATE_WAITING) else "failed"


class FollowedSource(TimeStampedModel):
    """A git source that refreshes follow: the platform repository it was fetched from, and how the last refresh
    ended."""

    repository_platform = models.CharField(
        _("platform"), max_length=10, choices=PlatformType.choices, blank=True, default=""
    )
    repository_id = models.CharField(_("platform repository id"), max_length=64, blank=True, default="")
    repository_path = models.TextField(_("platform repository"), blank=True, default="")
    checked_at = models.DateTimeField(_("last check"), null=True, blank=True)
    refresh_state = models.CharField(
        _("refresh state"), max_length=20, choices=RefreshState.choices, blank=True, default=""
    )
    refresh_reason = models.JSONField(_("refresh failure"), null=True, blank=True)

    class Meta:
        abstract = True

    @staticmethod
    def recorded(repository: RecordedRepository | None) -> dict[str, str]:
        """The fields that keep ``repository``."""
        return {f"repository_{key}": value for key, value in repository.as_dict().items()} if repository else {}

    @property
    def repository(self) -> RecordedRepository | None:
        """The platform repository DAIV used its own access for, if it did."""
        if not self.repository_id:
            return None
        return RecordedRepository(self.repository_platform, self.repository_id, self.repository_path)

    @property
    def refresh_problem(self) -> str:
        """The :class:`RefreshState`, or a plugin's :class:`MarketplaceProblem`, that keeps updates from it; empty when
        nothing does."""
        return self.refresh_state

    @property
    def refresh_attention(self) -> Attention | None:
        """What a list flags its last refresh with; ``None`` when that went well."""
        if self.refresh_problem in (RefreshState.FAILED, MarketplaceProblem.FAILED):
            return Attention.REFRESH_FAILED
        return Attention.NOT_UPDATING if self.refresh_problem else None

    @property
    def refresh_failure(self) -> str:
        """Why its last refresh failed, as the end of a sentence."""
        return Reason.from_dict(self.refresh_reason).failure if self.refresh_reason else ""


class PluginQuerySet(models.QuerySet["Plugin"]):
    def of_owner(self, user: User | None, scope: PluginScope) -> Self:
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

    def with_marketplace(self) -> Self:
        """Loads each plugin's marketplace, which :attr:`Plugin.refresh_problem` reads, without its document, which can
        be megabytes long. Call it after any ``select_related``."""
        return self.select_related("marketplace").defer("marketplace__document")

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
        """:meth:`status_counts` as ``user`` reads the list: a plugin of theirs that needs them counts under
        ``attention``, not its status."""
        counts = self.status_counts() | {"attention": 0}
        owned = self.of_owner(user, PluginScope.USER)
        if user.is_admin:
            owned |= self.of_owner(user, PluginScope.GLOBAL)
        for plugin in owned.with_namesakes().select_related("active_version").with_marketplace():
            if plugin.needs_attention and not plugin.is_shadowed:
                counts[LoadStatus(plugin.status).name.lower()] -= 1
                counts["attention"] += 1
        return counts

    def visible_get(self, user: User, pk: int) -> Plugin:
        """Plugin ``pk`` for reading. One ``user`` may not see answers as not found, so nobody can probe for it."""
        related = ("user", "installed_by", "active_version", "held_version")
        plugins = self.visible_to(user).with_namesakes().select_related(*related).with_marketplace()
        return get_object_or_404(plugins, pk=pk)

    def owned_get(self, user: User, pk: int) -> Plugin:
        """Plugin ``pk`` for an owner's action. One ``user`` sees without owning it is refused, not hidden."""
        plugin = self.visible_get(user, pk)
        if not plugin.is_owned_by(user):
            raise PermissionDenied("Only the plugin's owner can change it")
        return plugin

    def refreshable(self) -> Self:
        """The plugins whose source a refresh follows: not one that always gives the same files, nor one that stopped
        for good because its source leads to another repository, nor one from a marketplace, whose entry says where
        its next version is."""
        return (
            self
            .filter(sha256="", active_version__isnull=False, marketplace_name="")
            .exclude(ref__regex=f"^{GitSource.COMMIT.pattern}$")
            .exclude(refresh_state=RefreshState.REPOSITORY_CHANGED)
        )

    def of_fixed_marketplaces(self) -> Self:
        """The plugins of the marketplaces a scheduled refresh leaves alone, whose own sources may still move."""
        return self.filter(marketplace__isnull=False).exclude(marketplace__in=Marketplace.objects.refreshable())

    def resume(self, marketplace: Marketplace) -> int:
        """Link the plugins a removed marketplace left to ``marketplace``, added with its name and repository. Returns
        how many."""
        left = self.filter(marketplace=None, marketplace_name=marketplace.name)
        resumed = [
            plugin.pk
            for plugin in left.only("marketplace_url", "marketplace_platform", "marketplace_repository_id")
            if marketplace.is_recorded_by(plugin)
        ]
        return self.filter(pk__in=resumed).update(marketplace=marketplace, marketplace_url=marketplace.url)

    def install(
        self,
        user: User,
        scope: PluginScope,
        name: str,
        source: GitSource | ArchiveSource,
        repository: RecordedRepository | None,
        status: LoadStatus = LoadStatus.ACTIVE,
        **origin: Any,
    ) -> Plugin:
        """The new plugin ``user`` installs, still without a version. It keeps no query of an archive's URL, and
        ``origin`` holds what one installed from a marketplace keeps of it."""
        recorded = Plugin.recorded(repository)
        who = {"installed_by": user} if scope == PluginScope.GLOBAL else {"user": user}
        return self.create(scope=scope, name=name, status=status, **who, **source.as_record(), **recorded, **origin)


class PluginManager(models.Manager.from_queryset(PluginQuerySet)):  # ty: ignore[unsupported-base]
    pass


class Plugin(FollowedSource):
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
    active_version = models.ForeignKey(
        "plugins.PluginVersion", on_delete=models.RESTRICT, null=True, blank=True, related_name="+"
    )

    status = models.CharField(_("status"), max_length=10, choices=LoadStatus.choices, default=LoadStatus.ACTIVE)
    _option_values_encrypted = models.TextField(blank=True, null=True, editable=False)  # noqa: DJ001
    option_values = EncryptedJSONFieldDescriptor("option_values")

    held_version = models.ForeignKey(
        "plugins.PluginVersion", on_delete=models.RESTRICT, null=True, blank=True, related_name="+"
    )
    held_is_approved = models.BooleanField(_("held update approved"), default=False)
    _held_option_values_encrypted = models.TextField(blank=True, null=True, editable=False)  # noqa: DJ001
    held_option_values = EncryptedJSONFieldDescriptor("held_option_values")
    held_entry = models.CharField(
        _("held update's name in the marketplace"),
        max_length=PLUGIN_NAME_MAX_LENGTH,
        blank=True,
        default="",
        db_default="",
    )

    marketplace = models.ForeignKey(
        "plugins.Marketplace", on_delete=models.SET_NULL, null=True, blank=True, related_name="plugins"
    )
    marketplace_name = models.CharField(
        _("marketplace name"), max_length=PLUGIN_NAME_MAX_LENGTH, blank=True, default="", db_default=""
    )
    marketplace_url = models.TextField(_("marketplace repository URL"), blank=True, default="", db_default="")
    marketplace_platform = models.CharField(
        _("marketplace platform"), max_length=10, choices=PlatformType.choices, blank=True, default="", db_default=""
    )
    marketplace_repository_id = models.CharField(
        _("marketplace platform repository id"), max_length=64, blank=True, default="", db_default=""
    )
    marketplace_entry = models.CharField(
        _("name in the marketplace"), max_length=PLUGIN_NAME_MAX_LENGTH, blank=True, default="", db_default=""
    )
    # Differs from marketplace_entry while a rename waits or is refused. It outlives the listing's `renames`.
    found_entry = models.CharField(
        _("name in the marketplace at the last check"),
        max_length=PLUGIN_NAME_MAX_LENGTH,
        blank=True,
        default="",
        db_default="",
    )

    checked_commit = models.CharField(_("commit of the last check"), max_length=64, blank=True, default="")
    entry_digest = models.CharField(
        _("marketplace entry SHA-384 of the last check"), max_length=96, blank=True, default="", db_default=""
    )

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
            models.CheckConstraint(
                condition=Q(refresh_state__in=["", *RefreshState.values]), name="plugin_refresh_state_valid"
            ),
        ]
        indexes = [models.Index(fields=["name", "scope"], name="plugin_name_scope_idx")]

    def __str__(self) -> str:
        return self.name

    def is_owned_by(self, user: User) -> bool:
        """Whether ``user`` may change it: any admin for a global plugin, only its person for a personal one."""
        return user.is_admin if self.scope == PluginScope.GLOBAL else self.user_id == user.pk

    def lets_set_models(self, user: User) -> bool:
        """Whether ``user`` may choose its skills' models: whoever may change it, and an admin on a member's."""
        return user.is_admin or self.is_owned_by(user)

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
    def loads(self) -> bool:
        """Whether some run may load it, as :meth:`PluginQuerySet.pool_for` chooses."""
        return self.status != LoadStatus.DISABLED and not self.is_shadowed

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
        return self._config_of(self.active_version)

    @property
    def held_config(self) -> UserConfig:
        """The held version's options with the values they would have, those entered for it included.

        The update only asks for what the plugin has no value for, so a value the plugin has by now is the newer one.
        """
        return self._config_of(self.held_version, held=True)

    def _config_of(self, version: PluginVersion, *, held: bool = False) -> UserConfig:
        options = version.manifest.options
        entered: OptionValues = {}
        try:
            entered = (self.held_option_values or {}) if held else {}
            return UserConfig(options, {**entered, **(self.option_values or {})})
        except DecryptionError:
            return UserConfig({key: {**option, "default": None} for key, option in options.items()}, entered)

    def keep_values(self, values: OptionValues) -> None:
        """Make ``values`` the owner's, without saving the plugin."""
        # Values that can't be decrypted read as none, so an untouched form must not write over them.
        if values != self.user_config.values:
            self.option_values = values or None

    @property
    def holds(self) -> UpdateHolds:
        """What its held update waits for. Only a plugin with a ``held_version`` has any."""
        return UpdateHolds(
            self.active_version.manifest,
            self.user_config,
            self.held_version.manifest,
            self.held_config,
            is_approved=self.held_is_approved,
        )

    @property
    def needs_value(self) -> bool:
        """Whether a required option has no value, so its owner has something to do."""
        return self.active_version is not None and bool(self.user_config.missing)

    @property
    def attention(self) -> Attention | None:
        """What it needs its owner for; ``None`` when nothing does."""
        holds = self.holds if self.held_version else None
        if self.needs_value or (holds and holds.missing):
            return Attention.NEEDS_VALUE
        if holds:
            return Attention.UPDATE_WAITING
        return self.refresh_attention

    @property
    def needs_attention(self) -> bool:
        """Whether it has any :attr:`attention`, told without reading the held version."""
        return bool(self.held_version_id or self.refresh_problem) or self.needs_value

    @property
    def refresh_problem(self) -> str:
        if self.is_held_name_taken:
            return RefreshState.NAME_TAKEN
        if self.is_from_marketplace:
            if self.marketplace is None:
                return MarketplaceProblem.REMOVED
            if self.marketplace.refresh_state == RefreshState.FAILED:
                return MarketplaceProblem.FAILED
            if self.marketplace.refresh_state:
                return MarketplaceProblem.STOPPED
        if self.refresh_state == RefreshState.NAME_TAKEN and self._refused_name == self.held_name:
            # The held update's name is free again, whatever the last refresh found.
            return ""
        return self.refresh_state

    @property
    def held_name(self) -> str:
        """The new name its held update gives it; empty when it holds none that renames it."""
        if self.held_version is None or (name := self.held_version.manifest.name) == self.name:
            return ""
        return name

    @property
    def _refused_name(self) -> str:
        """The new name the last refresh couldn't give it."""
        if self.refresh_state != RefreshState.NAME_TAKEN or self.refresh_reason is None:
            return ""
        return self.refresh_reason["params"]["name"]

    @property
    def taken_name(self) -> str:
        """The new name that another global plugin keeps it from taking, while that stops its updates."""
        if self.refresh_problem != RefreshState.NAME_TAKEN:
            return ""
        return self.held_name if self.is_held_name_taken else self._refused_name

    @property
    def is_held_name_taken(self) -> bool:
        """Whether another global plugin has the new name of its held update now."""
        return bool(self.held_name) and self.namesake(self.held_name) is not None

    def namesake(self, name: str) -> Plugin | None:
        """The other plugin of its owner that is named ``name``."""
        owned = Plugin.objects.of_owner(self.user, PluginScope(self.scope))
        return owned.filter(name=name).exclude(pk=self.pk).only("pk", "name").first()

    @property
    def refresh_failure(self) -> str:
        if self.marketplace is not None and self.refresh_problem == MarketplaceProblem.FAILED:
            return self.marketplace.refresh_failure
        return super().refresh_failure

    @property
    def entry_problem(self) -> str:
        """Why DAIV can't use its marketplace entry, while that stops its updates."""
        if self.refresh_state != RefreshState.ENTRY_UNUSABLE or self.refresh_reason is None:
            return ""
        return str(Reason.from_dict(self.refresh_reason))

    @property
    def is_followed(self) -> bool:
        """Whether a refresh may still bring it an update."""
        return self.has_refresh and (self.is_from_marketplace or self.refresh_state != RefreshState.REPOSITORY_CHANGED)

    @property
    def has_refresh(self) -> bool:
        """Whether its owner may ask for a refresh."""
        return self.marketplace_id is not None if self.is_from_marketplace else not self.source.is_pinned

    @property
    def is_from_marketplace(self) -> bool:
        """Whether it was installed from a marketplace, which may have been removed since."""
        return bool(self.marketplace_name)

    @property
    def last_check(self) -> datetime:
        """When DAIV last looked at its source: installing it was the first time."""
        return self.checked_at or self.created

    @property
    def known_commit(self) -> str:
        """The commit it is up to date with."""
        return self.checked_commit or self.active_version.commit

    @property
    def source(self) -> GitSource | ArchiveSource:
        if self.sha256:
            return ArchiveSource(url=self.url, sha256=self.sha256)
        return GitSource(url=self.url, ref=self.ref, subdirectory=self.subdirectory)


class PluginSkillModel(TimeStampedModel):
    """The model and thinking level set for one skill or command of a plugin, on its page. It outlives the plugin's
    versions: a skill the active one lacks keeps its row, which no run applies."""

    plugin = models.ForeignKey(Plugin, on_delete=models.CASCADE, related_name="skill_models")
    name = models.TextField(_("name without the plugin's"))
    model = models.CharField(_("model"), max_length=255, blank=True, default="", db_default="")
    thinking_level = models.CharField(
        _("thinking level"),
        max_length=20,
        blank=True,
        default="",
        db_default="",
        choices=[*ThinkingLevelChoices.choices, (THINKING_OFF, THINKING_OFF_LABEL)],
    )

    class Meta:
        verbose_name = _("plugin skill model")
        verbose_name_plural = _("plugin skill models")
        constraints = [
            models.UniqueConstraint(fields=["plugin", "name"], name="plugin_skill_model_unique"),
            models.CheckConstraint(condition=~Q(model="", thinking_level=""), name="plugin_skill_model_not_empty"),
        ]

    def __str__(self) -> str:
        return f"{self.plugin}:{self.name}"

    @property
    def choice(self) -> ModelChoice:
        return ModelChoice(self.model, self.thinking_level)


class PluginVersionQuerySet(models.QuerySet["PluginVersion"]):
    def record(self, plugin: Plugin, commit: str, archive_digest: str, manifest: Manifest) -> PluginVersion:
        """The version of ``plugin`` with this content, stored if it is new."""
        version, _created = self.get_or_create(
            plugin=plugin,
            archive_digest=archive_digest,
            manifest_digest=manifest.digest,
            defaults={"commit": commit, "manifest_data": manifest.as_dict()},
        )
        return version

    @staticmethod
    def _is_used() -> Exists:
        return Exists(Plugin.objects.filter(Q(active_version=OuterRef("pk")) | Q(held_version=OuterRef("pk"))))

    def in_use(self) -> Self:
        """The versions that are a plugin's active or held one."""
        return self.filter(self._is_used())

    def unused(self) -> Self:
        return self.filter(~self._is_used())

    def mark_retired(self) -> None:
        """Record since when each version is no longer in use, and forget it for one that is again."""
        self.filter(retired_at=None).unused().update(retired_at=timezone.now())
        self.exclude(retired_at=None).in_use().update(retired_at=None)


class PluginVersionManager(models.Manager.from_queryset(PluginVersionQuerySet)):  # ty: ignore[unsupported-base]
    pass


class PluginVersion(models.Model):
    """One version of a plugin's content, identified by the digests of its archive and of its manifest."""

    plugin = models.ForeignKey(Plugin, on_delete=models.CASCADE, related_name="versions")
    commit = models.CharField(_("commit or archive SHA-256"), max_length=64)
    archive_digest = models.CharField(_("archive SHA-384"), max_length=96)
    manifest_digest = models.CharField(_("manifest SHA-384"), max_length=96)
    manifest_data = models.JSONField(_("manifest"))
    created = CreationDateTimeField(_("created"))
    retired_at = models.DateTimeField(_("no longer in use since"), null=True, blank=True)

    objects: ClassVar[PluginVersionManager] = PluginVersionManager()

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


class MarketplaceQuerySet(models.QuerySet["Marketplace"]):
    def refreshable(self) -> Self:
        """The marketplaces a scheduled refresh checks: not one added at a commit, unless its last refresh went wrong
        and its page still says so."""
        return self.exclude(ref__regex=f"^{GitSource.COMMIT.pattern}$", refresh_state="")

    def without_documents(self) -> Self:
        """Leaves out each ``marketplace.json``, which can be megabytes long."""
        return self.defer("document")

    def asking_for_removals(self) -> Self:
        """Those that ask to remove an installed plugin they stop listing."""
        return self.filter(document__forceRemoveDeletedPlugins=True)

    def with_plugins(self) -> Self:
        """Loads the plugins installed from each, as far as :class:`plugins.pages.InstalledPlugins` reads them."""
        plugins = Plugin.objects.only("name", "marketplace_id", "marketplace_entry").order_by("name")
        return self.prefetch_related(Prefetch("plugins", queryset=plugins))


class MarketplaceManager(models.Manager.from_queryset(MarketplaceQuerySet)):  # ty: ignore[unsupported-base]
    pass


class Marketplace(FollowedSource):
    """A git repository that lists plugins, for the admins to install from. Its listing is ``document``, read by
    :class:`~plugins.marketplace_listing.Listing` as of ``commit``."""

    name = models.CharField(_("name"), max_length=PLUGIN_NAME_MAX_LENGTH, unique=True)
    url = models.TextField(_("repository URL"))
    ref = models.TextField(_("branch, tag or commit"), blank=True, default="")
    document = models.JSONField(_("marketplace.json"))
    commit = models.CharField(_("commit"), max_length=64)
    plugin_count = models.PositiveIntegerField(_("number of plugins"))
    refreshed_at = models.DateTimeField(_("last successful check"))

    objects: ClassVar[MarketplaceManager] = MarketplaceManager()

    class Meta:
        ordering = ["name"]
        verbose_name = _("marketplace")
        verbose_name_plural = _("marketplaces")
        constraints = [
            models.CheckConstraint(
                condition=Q(refresh_state__in=["", *RefreshState.values]), name="marketplace_refresh_state_valid"
            )
        ]

    def __str__(self) -> str:
        return self.name

    @property
    def source(self) -> GitSource:
        return GitSource(url=self.url, ref=self.ref)

    def url_on(self, platform: PlatformAddresses) -> str:
        """Where its repository is now, while ``platform`` is connected. A refresh follows a rename on the platform and
        records the new path, while an install or an add is refused the old one."""
        path = self.repository_path
        return platform.web.url(path) if path and platform.repo_id(self.url) not in (None, path) else self.url

    def recorded_for(self, entry: str) -> dict[str, Any]:
        """The fields a plugin installed from the entry named ``entry`` keeps of this marketplace."""
        return {
            "marketplace": self,
            "marketplace_name": self.name,
            "marketplace_url": self.url,
            "marketplace_platform": self.repository_platform,
            "marketplace_repository_id": self.repository_id,
            "marketplace_entry": entry,
        }

    @property
    def plugin_ids(self) -> list[int]:
        """The plugins installed from it."""
        return list(Plugin.objects.filter(marketplace=self).order_by("pk").values_list("pk", flat=True))

    def is_recorded_by(self, plugin: Plugin) -> bool:
        """Whether ``plugin`` was installed from this marketplace's repository, renamed or not."""
        if plugin.marketplace_repository_id:
            return (plugin.marketplace_platform, plugin.marketplace_repository_id) == (
                self.repository_platform,
                self.repository_id,
            )
        return GitSource(plugin.marketplace_url).repository == self.source.repository

    @property
    def needs_attention(self) -> bool:
        """Whether its last refresh failed or stopped."""
        return bool(self.refresh_state)

    @property
    def label(self) -> str:
        """The state a list shows it in."""
        if self.refresh_attention:
            return str(self.refresh_attention.label)
        return gettext("Pinned") if self.source.is_pinned else gettext("Up to date")

    @property
    def tone(self) -> str:
        """The ``_row_state.html`` tone of :attr:`label`."""
        if self.refresh_attention:
            return self.refresh_attention.tone
        return "pending" if self.source.is_pinned else "success"


class ChangeReason(models.TextChoices):
    """What a marketplace did to a plugin installed from it."""

    UNLISTED = "unlisted", _("No longer listed")
    ENDED = "ended", _("Renamed to nothing")
    ENTRY_RENAMED = "entry_renamed", _("Renamed by the marketplace")
    PLUGIN_RENAMED = "plugin_renamed", _("Took its name in the marketplace")


class MarketplaceChangeQuerySet(models.QuerySet["MarketplaceChange"]):
    def shown(self) -> Self:
        """What the admins haven't dismissed, the newest first."""
        return self.filter(is_dismissed=False)

    def latest_rename(self, plugin: Plugin) -> MarketplaceChange | None:
        return self.filter(plugin=plugin).exclude(new_name="").first()


class MarketplaceChangeManager(models.Manager.from_queryset(MarketplaceChangeQuerySet)):  # ty: ignore[unsupported-base]
    pass


class MarketplaceChange(models.Model):
    """A plugin that a marketplace renamed or removed. It holds copies, so it outlives both."""

    plugin = models.ForeignKey(
        Plugin, on_delete=models.SET_NULL, null=True, blank=True, related_name="marketplace_changes"
    )
    old_name = models.CharField(_("name before"), max_length=PLUGIN_NAME_MAX_LENGTH)
    new_name = models.CharField(
        _("new name"), max_length=PLUGIN_NAME_MAX_LENGTH, blank=True, default="", help_text=_("Empty for a removal.")
    )
    marketplace_name = models.CharField(_("marketplace name"), max_length=PLUGIN_NAME_MAX_LENGTH)
    reason = models.CharField(_("reason"), max_length=20, choices=ChangeReason.choices)
    created = CreationDateTimeField(_("date"))
    is_dismissed = models.BooleanField(_("dismissed"), default=False)

    objects: ClassVar[MarketplaceChangeManager] = MarketplaceChangeManager()

    class Meta:
        ordering = ["-created", "-pk"]
        verbose_name = _("marketplace change")
        verbose_name_plural = _("marketplace changes")
        constraints = [
            models.CheckConstraint(condition=Q(reason__in=ChangeReason.values), name="marketplace_change_reason_valid")
        ]

    def __str__(self) -> str:
        return f"{self.old_name} → {self.new_name}" if self.new_name else self.old_name

    @property
    def is_removal(self) -> bool:
        return not self.new_name
