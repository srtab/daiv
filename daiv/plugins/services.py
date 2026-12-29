"""Installs a plugin in two fetches, as a worker runs them, and removes one.

The review's fetch stores nothing: its outcome waits in the cache for the page that asked for it. **Install** sends
back the review's signed token, and a second fetch stores the plugin only when it finds the reviewed version again.
"""

from __future__ import annotations

import json
import logging
import secrets
import time
from dataclasses import asdict, dataclass, replace
from enum import StrEnum
from typing import TYPE_CHECKING, Any, Self

from django.contrib.auth import get_user_model
from django.core import signing
from django.core.cache import cache
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.db.models import Q

from accounts.models import Role
from core.encryption import decrypt_value, encrypt_value
from core.models import LoadStatus
from core.ssrf import PublicResolver
from plugins.archives import ArchiveFetcher
from plugins.conf import settings
from plugins.manifest import Manifest, ManifestReader
from plugins.marketplace_entries import EntryOrigin, ListedPlugin
from plugins.models import Plugin, PluginScope, PluginSkillModel, PluginVersion
from plugins.platform import InstallerAccess, RecordedRepository
from plugins.reasons import Code, PluginRefusedError, Reason
from plugins.signals import plugin_changed
from plugins.sources import ArchiveSource, GitSource, PluginFetcher, PluginSource, SourceFetcher
from plugins.storage import PluginArchive
from plugins.updates import PluginUpdate
from plugins.user_config import UserConfig

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

    from django.tasks import Task

    from accounts.models import User
    from core.model_choice import ModelChoice
    from plugins.sources import FetchedPlugin
    from plugins.user_config import OptionValues

logger = logging.getLogger("daiv.plugins")


@dataclass(frozen=True)
class ReviewedVersion:
    """What a review showed: the only version its **Install** may store."""

    source: GitSource | ArchiveSource
    commit: str
    archive_digest: str
    manifest_digest: str
    repository: RecordedRepository | None = None
    scope: PluginScope = PluginScope.USER
    origin: EntryOrigin | None = None

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> Self:
        repository = data.get("repository")
        fields: dict[str, Any] = {
            **data,
            "source": PluginSource.from_dict(data["source"]),
            "repository": RecordedRepository(**repository) if repository else None,
            "scope": PluginScope(data.get("scope", PluginScope.USER)),
            "origin": EntryOrigin.of(data),
        }
        return cls(**fields)

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


class ReviewToken:
    """Signs what a review showed to its installer, for ``PLUGINS_REVIEW_TTL``."""

    SALT = "plugins.review"

    @classmethod
    def _signer(cls) -> signing.TimestampSigner:
        return signing.TimestampSigner(salt=cls.SALT, algorithm="sha384")

    @classmethod
    def sign(cls, user_id: int, reviewed: ReviewedVersion) -> str:
        return cls._signer().sign_object({"user": user_id, "reviewed": reviewed.as_dict()})

    @classmethod
    def origin(cls, user_id: int, token: str) -> EntryOrigin | None:
        """The marketplace entry ``token`` is about, once expired too; ``None`` when it names none. It says where to
        lead its person, never what they may install."""
        try:
            data = cls._signer().unsign_object(token)
        except signing.BadSignature:
            return None
        return EntryOrigin.of(data["reviewed"]) if data["user"] == user_id else None

    @classmethod
    def read(cls, user_id: int, token: str) -> ReviewedVersion:
        """What ``token`` names.

        Raises :class:`PluginRefusedError` when it expired, was altered or is another person's.
        """
        try:
            data = cls._signer().unsign_object(token, max_age=settings.REVIEW_TTL)
        except signing.BadSignature:
            raise PluginRefusedError(Code.REVIEW_EXPIRED) from None
        if data["user"] != user_id:
            raise PluginRefusedError(Code.REVIEW_EXPIRED)
        return ReviewedVersion.from_dict(data["reviewed"])


class FetchStatus(StrEnum):
    RUNNING = "running"
    REVIEWED = "reviewed"
    INSTALLED = "installed"
    ADDED = "added"
    REFUSED = "refused"


class Fetch:
    """One fetch as its page follows it, kept in the cache under its person and its id. A person has one at a time, from
    its start to its end, since each holds a worker that everyone's short tasks share.

    Args:
        user_id: Who asked for it.
        fetch_id: Its id.
        source: What it fetches; a page that only follows the fetch leaves it out.
        scope: Who the plugin is for.
        origin: The marketplace entry it is of, for a plugin from one.
    """

    # How long a finished review waits for its page to ask: one that polls less often has been left.
    PAGE_SECONDS = 30
    # What a worker may need besides the fetch itself; a fetch still running after that lost its worker.
    MARGIN_SECONDS = 60
    NO_SOURCE = GitSource(url="")

    def __init__(
        self,
        user_id: int,
        fetch_id: str,
        source: GitSource | ArchiveSource = NO_SOURCE,
        scope: PluginScope = PluginScope.USER,
        origin: EntryOrigin | None = None,
    ) -> None:
        self.id = fetch_id
        self.source = source
        self.scope = scope
        self.origin = origin
        self._user_id = user_id
        self._key = f"plugins:fetch:{user_id}:{fetch_id}"
        self._slot = f"plugins:fetching:{user_id}"

    @classmethod
    def start(
        cls,
        user_id: int,
        source: GitSource | ArchiveSource,
        scope: PluginScope = PluginScope.USER,
        origin: EntryOrigin | None = None,
        **data: Any,
    ) -> Self:
        """A fetch for a worker to take, with the ``data`` it needs besides what the page asked for.

        Raises :class:`PluginRefusedError` while another of the person's fetches is queued or running.
        """
        fetch = cls(user_id, secrets.token_urlsafe(16), source, scope, origin)
        if not cache.add(fetch._slot, fetch.id, settings.REVIEW_TTL):
            raise PluginRefusedError(Code.FETCH_RUNNING)
        fetch._write(FetchStatus.RUNNING, settings.REVIEW_TTL, **data)
        return fetch

    @classmethod
    def take(cls, user_id: int, fetch_id: str) -> tuple[Self, dict[str, Any]] | None:
        """The fetch :meth:`start` left for the worker and its state, or ``None`` when it expired in the queue. They
        aren't in the task's arguments, which the database keeps: an archive's URL may hold a credential."""
        state = cls(user_id, fetch_id).read()
        if state is None:
            logger.warning("The plugin fetch %s expired before a worker took it", fetch_id)
            return None
        return cls(user_id, fetch_id, *cls.asked(state), EntryOrigin.of(state)), state

    @staticmethod
    def asked(state: Mapping[str, Any]) -> tuple[GitSource | ArchiveSource, PluginScope]:
        """The source and the scope a fetch's ``state`` was started with."""
        return PluginSource.from_dict(state["source"]), PluginScope(state.get("scope", PluginScope.USER))

    @staticmethod
    def option_values(state: Mapping[str, Any]) -> OptionValues:
        """The option values an install was started with."""
        stored = state.get("option_values")
        return json.loads(decrypt_value(stored)) if stored else {}

    @classmethod
    def refuse(
        cls,
        user_id: int,
        source: GitSource | ArchiveSource,
        reason: Reason,
        scope: PluginScope = PluginScope.USER,
        origin: EntryOrigin | None = None,
    ) -> Self:
        """A fetch refused before a worker could take it."""
        fetch = cls(user_id, secrets.token_urlsafe(16), source, scope, origin)
        fetch._write(FetchStatus.REFUSED, settings.REVIEW_TTL, reason=reason.as_dict())
        return fetch

    def read(self) -> dict[str, Any] | None:
        """The fetch's state. Reading a finished one keeps it for its page."""
        state = cache.get(self._key)
        if state is not None and state["status"] != FetchStatus.RUNNING:
            cache.touch(self._key, settings.REVIEW_TTL)
        return state

    def cancel(self) -> None:
        """End the fetch. One no worker began yet makes way for the person's next at once."""
        cache.set(f"{self._key}:cancelled", True, settings.REVIEW_TTL)
        # Read after the write above, as ``begin`` does the reverse: one of the two always sees the other.
        state = cache.get(self._key)
        if state is not None and not state.get("begun"):
            self.release()

    def release(self) -> None:
        """Let the person start another fetch."""
        if cache.get(self._slot) == self.id:
            cache.delete(self._slot)

    def forget(self) -> None:
        cache.delete(self._key)

    def begin(self) -> None:
        """Raises :class:`PluginRefusedError` when the person cancelled the fetch while it was queued."""
        timeout = settings.FETCH_TIMEOUT_SECONDS + self.MARGIN_SECONDS
        self._write(FetchStatus.RUNNING, timeout, begun=True)
        if self.is_cancelled():
            raise PluginRefusedError(Code.CANCELLED)
        cache.touch(self._slot, timeout)

    def is_cancelled(self) -> bool:
        return cache.get(f"{self._key}:cancelled") is not None

    def finish(self, status: FetchStatus, **data: Any) -> None:
        """Keep the outcome for the page: a review, which holds a whole manifest, only until the person has left."""
        self._write(status, self.PAGE_SECONDS if status == FetchStatus.REVIEWED else settings.REVIEW_TTL, **data)
        self.release()

    def enqueue(self, task: Task) -> None:
        """Hand the fetch to a worker that runs ``task``."""
        try:
            task.enqueue(user_id=self._user_id, fetch_id=self.id)
        except Exception:
            self.release()
            raise

    def run(self, work: Callable[[], None], *, interrupted: Code = Code.INTERRUPTED) -> None:
        """Run ``work``, which finishes the fetch, and keep for the page why it was refused or, under the code
        ``interrupted``, that it didn't finish."""
        try:
            self.begin()
            work()
        except PluginRefusedError as refused:
            logger.warning("Refused the plugin source %s: %s", self.source.label, refused)
            reason = Reason.of(interrupted) if refused.reason.code == Code.INTERRUPTED else refused.reason
            self.finish(FetchStatus.REFUSED, reason=reason.as_dict())
        except Exception:
            # Safe to end here: nothing was stored, and the page says the fetch didn't finish.
            logger.exception("Could not fetch the plugin source %s", self.source.label)
            self.finish(FetchStatus.REFUSED, reason=Reason.of(interrupted).as_dict())

    def _write(self, status: FetchStatus, timeout: int, **data: Any) -> None:
        asked: dict[str, Any] = {"source": self.source.as_dict(), "scope": self.scope.value}
        if self.origin is not None:
            asked["origin"] = asdict(self.origin)
        cache.set(self._key, {"status": status.value, **asked, **data}, timeout)


class PluginService:
    """Fetches, installs and removes plugins for one person, and for everyone when they are an admin.

    Args:
        user: Who acts.
    """

    def __init__(self, user: User) -> None:
        self.user = user

    def start_review(self, source: GitSource | ArchiveSource, scope: PluginScope = PluginScope.USER) -> Fetch:
        """Fetch ``source`` in a worker, for a review.

        Raises :class:`PluginRefusedError` when the plugin's owner holds as many plugins as they may, or the person has
        a fetch going.
        """
        from plugins.tasks import review_plugin_task

        scope = self._allowed(scope)
        self._check_limit(scope)
        fetch = Fetch.start(self.user.pk, source, scope)
        fetch.enqueue(review_plugin_task)
        return fetch

    def start_listed_review(self, origin: EntryOrigin) -> Fetch:
        """Fetch the plugin a marketplace lists under ``origin`` in a worker, for a review.

        Raises :class:`PluginRefusedError` when the person isn't an admin, the marketplace doesn't list a plugin DAIV
        can install there, the site holds as many global plugins as it may, or the person has a fetch going.
        """
        from plugins.tasks import review_plugin_task

        self._check_admin()
        listed = ListedPlugin.read(origin)
        self._check_limit(PluginScope.GLOBAL)
        fetch = Fetch.start(self.user.pk, listed.source, PluginScope.GLOBAL, listed.origin)
        fetch.enqueue(review_plugin_task)
        return fetch

    def start_install(
        self, token: str, status: LoadStatus = LoadStatus.ACTIVE, values: OptionValues | None = None
    ) -> Fetch:
        """Fetch what ``token``'s review showed again, in a worker, and install it with ``status`` and the option
        ``values`` the person entered.

        Raises :class:`PluginRefusedError` when the token isn't valid for the person, or they have a fetch going.
        """
        from plugins.tasks import install_plugin_task

        reviewed = ReviewToken.read(self.user.pk, token)
        if reviewed.origin is not None:
            self._check_admin()
        fetch = Fetch.start(
            self.user.pk,
            reviewed.source,
            reviewed.scope,
            reviewed.origin,
            reviewed=reviewed.as_dict(),
            load_status=status.value,
            option_values=encrypt_value(json.dumps(values or {})),
        )
        fetch.enqueue(install_plugin_task)
        return fetch

    @staticmethod
    def _blocked_hosts(manifest: Manifest) -> list[str]:
        """The hosts of ``manifest``'s MCP servers that DAIV can't connect to now, among those looked up in ten seconds.
        One from an option isn't known yet."""
        blocked = []
        deadline = time.monotonic() + 10
        for host in dict.fromkeys(server.fixed_host for server in manifest.servers.values() if server.fixed_host):
            if (left := deadline - time.monotonic()) <= 0:
                break
            if not PublicResolver.reaches(host, timeout=min(left, 3.0)):
                blocked.append(host)
        return blocked

    def remove(self, plugin: Plugin) -> None:
        plugin.delete()

    def set_skill_model(self, plugin: Plugin, name: str, choice: ModelChoice) -> None:
        """Make ``choice`` the model and thinking level of ``plugin``'s skill or command ``name``, without the plugin's
        name, from the next run on; an empty one drops what was set.

        Raises :class:`Plugin.DoesNotExist` when the plugin was removed meanwhile.
        """
        if not plugin.lets_set_models(self.user):
            raise PermissionDenied("Only the plugin's owner or an admin can set its skills' models")
        with transaction.atomic():
            Plugin.objects.select_for_update(no_key=True).only("pk").get(pk=plugin.pk)
            if choice:
                PluginSkillModel.objects.update_or_create(
                    plugin_id=plugin.pk,
                    name=name,
                    defaults={"model": choice.model, "thinking_level": choice.thinking_level},
                )
            else:
                PluginSkillModel.objects.filter(plugin_id=plugin.pk, name=name).delete()

    @staticmethod
    def save_settings(
        plugin: Plugin, status: LoadStatus, values: OptionValues, server_statuses: Mapping[str, LoadStatus]
    ) -> bool:
        """Keep what ``plugin``'s owner set on its page, for the runs that start from now on. Returns whether that
        activated its held update, which may have waited for one of the values."""
        with transaction.atomic():
            # A refresh may have moved it to another version since the page read it.
            plugin.refresh_from_db(from_queryset=Plugin.objects.select_for_update())
            values = {key: value for key, value in values.items() if key in plugin.active_version.manifest.options}
            plugin.status = status
            plugin.keep_values(values)
            plugin.save(update_fields=["status", "_option_values_encrypted", "modified"])
            plugin_changed.send(
                sender=Plugin, plugin=plugin, new_server_status=LoadStatus.DISABLED, server_statuses=server_statuses
            )
            return plugin.held_version is not None and PluginUpdate(plugin).settle()

    def run_review(self, fetch: Fetch) -> None:
        """The review's fetch: leaves its outcome in ``fetch`` and stores nothing else."""

        def review() -> None:
            listed = self._listed(fetch.origin)
            if listed is not None:
                fetch.source = listed.source
            try:
                fetched, archive, manifest = self._read(fetch.source, listed, cancelled=fetch.is_cancelled)
            except PluginRefusedError as refused:
                if listed is None or refused.reason.code != Code.NOT_FOUND:
                    raise
                raise PluginRefusedError(Code.ENTRY_NOT_FOUND, source=fetch.source.label) from refused
            self._check_name(manifest.name, fetch.scope)
            reviewed = ReviewedVersion(
                fetch.source,
                fetched.commit,
                archive.digest,
                manifest.digest,
                fetched.repository,
                fetch.scope,
                fetch.origin,
            )
            fetch.finish(
                FetchStatus.REVIEWED,
                commit=fetched.commit,
                manifest=manifest.as_dict(),
                repository=fetched.repository.as_dict() if fetched.repository else None,
                blocked_hosts=self._blocked_hosts(manifest),
                token=ReviewToken.sign(self.user.pk, reviewed),
            )

        fetch.run(review)

    def run_install(
        self,
        fetch: Fetch,
        reviewed: ReviewedVersion,
        status: LoadStatus = LoadStatus.ACTIVE,
        values: OptionValues | None = None,
    ) -> None:
        """**Install**'s fetch: stores the plugin when it finds the reviewed version again."""

        def install() -> None:
            plugin = self.install(reviewed, status, values)
            fetch.finish(FetchStatus.INSTALLED, plugin_id=plugin.pk)

        fetch.run(install)

    def install(
        self, reviewed: ReviewedVersion, status: LoadStatus = LoadStatus.ACTIVE, values: OptionValues | None = None
    ) -> Plugin:
        """Fetch the reviewed commit again and store it, with ``status`` and the option ``values``, as the plugin of
        whom the review was for.

        Raises :class:`PluginRefusedError` when it isn't the reviewed version, a required option has no value, or its
        owner can't hold it anymore. One from a marketplace is also refused when the marketplace doesn't list it as
        reviewed anymore, or the person isn't an admin.
        """
        listed = self._listed(reviewed.origin)
        if listed is not None and not listed.is_at(reviewed.source):
            raise PluginRefusedError(Code.REVIEW_EXPIRED)
        try:
            fetched, archive, manifest = self._read(reviewed.source.at(reviewed.commit), listed)
        except PluginRefusedError as refused:
            if refused.reason.code != Code.NOT_FOUND:
                raise
            logger.warning("Could not fetch %s again to install it: %s", reviewed.source.label, refused)
            raise PluginRefusedError(Code.REVIEW_EXPIRED) from refused
        found = replace(
            reviewed,
            commit=fetched.commit,
            archive_digest=archive.digest,
            manifest_digest=manifest.digest,
            repository=fetched.repository,
        )
        if found != reviewed:
            raise PluginRefusedError(Code.REVIEW_EXPIRED)
        config = UserConfig(manifest.options, values)
        if missing := config.missing:
            raise PluginRefusedError(Code.OPTION_VALUES, option=config.title(missing[0]))
        with transaction.atomic():
            scope = self.lock_owner(reviewed.scope)
            recorded = {}
            if listed is not None:
                self._check_admin()
                listed.check_unchanged()
                recorded = listed.marketplace.recorded_for(listed.entry.name)
            self._check_name(manifest.name, scope)
            self._check_limit(scope)
            archive.store()
            plugin = Plugin.objects.install(
                self.user, scope, manifest.name, reviewed.source, reviewed.repository, status, **recorded
            )
            plugin.active_version = PluginVersion.objects.record(plugin, fetched.commit, archive.digest, manifest)
            plugin.option_values = values or None
            plugin.save(update_fields=["active_version", "_option_values_encrypted"])
            plugin_changed.send(sender=Plugin, plugin=plugin, new_server_status=LoadStatus.ACTIVE, server_statuses={})
        return plugin

    def _check_admin(self) -> None:
        if not self.user.is_admin:
            raise PluginRefusedError(Code.INSTALL_NOT_ADMIN)

    def _listed(self, origin: EntryOrigin | None) -> ListedPlugin | None:
        """What the marketplace lists under ``origin`` now; ``None`` for a plugin that isn't from one.

        Raises :class:`PluginRefusedError` when the person isn't an admin, or DAIV can't install it from there.
        """
        if origin is None:
            return None
        self._check_admin()
        return ListedPlugin.read(origin)

    def _read(
        self,
        source: GitSource | ArchiveSource,
        listed: ListedPlugin | None = None,
        *,
        cancelled: Callable[[], bool] = lambda: False,
    ) -> tuple[FetchedPlugin, PluginArchive, Manifest]:
        fetcher: SourceFetcher[Any]
        if isinstance(source, ArchiveSource):
            fetcher = ArchiveFetcher(source, cancelled=cancelled)
        else:
            fetcher = PluginFetcher(source, platform=InstallerAccess(self.user), cancelled=cancelled)
        fetched = fetcher.fetch()
        manifest = ManifestReader(
            fetched.files,
            folder_name=fetched.folder_name,
            subdirectory=source.subdirectory,
            check=fetcher.check,
            listed=listed.entry.manifest if listed else None,
        ).read()
        return fetched, PluginArchive.build(fetched.files), manifest

    def _allowed(self, scope: PluginScope) -> PluginScope:
        """``scope`` for an admin; whatever a member asks for is theirs alone."""
        return scope if self.user.is_admin else PluginScope.USER

    def lock_owner(self, scope: PluginScope) -> PluginScope:
        """Keep every other install of the same owner waiting until the transaction ends, and return the scope the
        person may still install for. The admins own the global plugins as one group, so all of them are locked.

        Raises :class:`PluginRefusedError` when the person's account is no longer active.
        """
        owners = Q(pk=self.user.pk)
        if scope == PluginScope.GLOBAL:
            owners |= Q(role=Role.ADMIN)
        people = get_user_model().objects.select_for_update(no_key=True).order_by("pk")
        list(people.filter(owners).values_list("pk", flat=True))
        # Read under the lock: a demotion or deactivation committed before it must count.
        self.user.refresh_from_db(fields=["role", "is_active"])
        if not self.user.is_active:
            raise PluginRefusedError(Code.ACCOUNT_INACTIVE)
        return self._allowed(scope)

    def _check_name(self, name: str, scope: PluginScope) -> None:
        if Plugin.objects.of_owner(self.user, scope).filter(name=name).exists():
            code = Code.GLOBAL_NAME_TAKEN if scope == PluginScope.GLOBAL else Code.NAME_TAKEN
            raise PluginRefusedError(code, name=name)

    def _check_limit(self, scope: PluginScope) -> None:
        if Plugin.objects.of_owner(self.user, scope).count() >= settings.MAX_PER_PERSON:
            code = Code.GLOBAL_LIMIT_REACHED if scope == PluginScope.GLOBAL else Code.LIMIT_REACHED
            raise PluginRefusedError(code, max=settings.MAX_PER_PERSON)
