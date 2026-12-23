"""Installs a plugin in two fetches, as a worker runs them, and removes one.

The review's fetch stores nothing: its outcome waits in the cache for the page that asked for it. **Install** sends
back the review's signed token, and a second fetch stores the plugin only when it finds the reviewed version again.
"""

from __future__ import annotations

import logging
import secrets
from dataclasses import asdict, dataclass
from enum import StrEnum
from typing import TYPE_CHECKING, Any, Self

from django.contrib.auth import get_user_model
from django.core import signing
from django.core.cache import cache
from django.db import transaction

from plugins.archives import ArchiveFetcher
from plugins.conf import settings
from plugins.manifest import Manifest, ManifestReader
from plugins.models import Plugin, PluginVersion
from plugins.platform import PlatformAccess, RecordedRepository
from plugins.reasons import Code, PluginRefusedError, Reason
from plugins.sources import ArchiveSource, GitSource, PluginFetcher, PluginSource, SourceFetcher
from plugins.storage import PluginArchive

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

    from accounts.models import User
    from plugins.sources import FetchedPlugin

logger = logging.getLogger("daiv.plugins")


@dataclass(frozen=True)
class ReviewedVersion:
    """What a review showed: the only version its **Install** may store."""

    source: GitSource | ArchiveSource
    commit: str
    archive_digest: str
    manifest_digest: str
    repository: RecordedRepository | None = None

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> Self:
        repository = data.get("repository")
        fields: dict[str, Any] = {
            **data,
            "source": PluginSource.from_dict(data["source"]),
            "repository": RecordedRepository(**repository) if repository else None,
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
    REFUSED = "refused"


class Fetch:
    """One fetch as its page follows it, kept in the cache under its person and its id.

    Args:
        user_id: Who asked for it.
        fetch_id: Its id.
        source: What it fetches; a page that only follows the fetch leaves it out.
    """

    # How long a finished review waits for its page to ask: one that polls less often has been left.
    PAGE_SECONDS = 30
    # What a worker may need besides the fetch itself; a fetch still running after that lost its worker.
    MARGIN_SECONDS = 60
    NO_SOURCE = GitSource(url="")

    def __init__(self, user_id: int, fetch_id: str, source: GitSource | ArchiveSource = NO_SOURCE) -> None:
        self.id = fetch_id
        self.source = source
        self._key = f"plugins:fetch:{user_id}:{fetch_id}"

    @classmethod
    def start(cls, user_id: int, source: GitSource | ArchiveSource, **data: Any) -> Self:
        """A fetch for a worker to take, with the ``data`` it needs besides the source."""
        fetch = cls(user_id, secrets.token_urlsafe(16), source)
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
        return cls(user_id, fetch_id, PluginSource.from_dict(state["source"])), state

    @classmethod
    def refuse(cls, user_id: int, source: GitSource | ArchiveSource, reason: Reason) -> Self:
        """A fetch refused before a worker could take it."""
        fetch = cls(user_id, secrets.token_urlsafe(16), source)
        fetch._write(FetchStatus.REFUSED, settings.REVIEW_TTL, reason=reason.as_dict())
        return fetch

    def read(self) -> dict[str, Any] | None:
        """The fetch's state. Reading a finished one keeps it for its page."""
        state = cache.get(self._key)
        if state is not None and state["status"] != FetchStatus.RUNNING:
            cache.touch(self._key, settings.REVIEW_TTL)
        return state

    def cancel(self) -> None:
        cache.set(f"{self._key}:cancelled", True, settings.REVIEW_TTL)

    def forget(self) -> None:
        cache.delete(self._key)

    def begin(self) -> None:
        self._write(FetchStatus.RUNNING, settings.FETCH_TIMEOUT_SECONDS + self.MARGIN_SECONDS)

    def is_cancelled(self) -> bool:
        return cache.get(f"{self._key}:cancelled") is not None

    def finish(self, status: FetchStatus, **data: Any) -> None:
        """Keep the outcome for the page: a review, which holds a whole manifest, only until the person has left."""
        self._write(status, self.PAGE_SECONDS if status == FetchStatus.REVIEWED else settings.REVIEW_TTL, **data)

    def _write(self, status: FetchStatus, timeout: int, **data: Any) -> None:
        cache.set(self._key, {"status": status.value, "source": self.source.as_dict(), **data}, timeout)


class PluginService:
    """Fetches, installs and removes one person's plugins.

    Args:
        user: Whose plugins.
    """

    def __init__(self, user: User) -> None:
        self.user = user

    def start_review(self, source: GitSource | ArchiveSource) -> Fetch:
        """Fetch ``source`` in a worker, for a review.

        Raises :class:`PluginRefusedError` when the person holds as many plugins as they may.
        """
        from plugins.tasks import review_plugin_task

        self._check_limit()
        fetch = Fetch.start(self.user.pk, source)
        review_plugin_task.enqueue(user_id=self.user.pk, fetch_id=fetch.id)
        return fetch

    def start_install(self, token: str) -> Fetch:
        """Fetch what ``token``'s review showed again, in a worker, and install it.

        Raises :class:`PluginRefusedError` when the token isn't valid for the person.
        """
        from plugins.tasks import install_plugin_task

        reviewed = ReviewToken.read(self.user.pk, token)
        fetch = Fetch.start(self.user.pk, reviewed.source, reviewed=reviewed.as_dict())
        install_plugin_task.enqueue(user_id=self.user.pk, fetch_id=fetch.id)
        return fetch

    def remove(self, plugin: Plugin) -> None:
        plugin.delete()

    def run_review(self, fetch: Fetch) -> None:
        """The review's fetch: leaves its outcome in ``fetch`` and stores nothing else."""

        def review() -> None:
            fetched, archive, manifest = self._read(fetch.source, cancelled=fetch.is_cancelled)
            if manifest.unset_option:
                raise PluginRefusedError(Code.OPTION_VALUES, option=manifest.unset_option)
            self._check_name(manifest.name)
            reviewed = ReviewedVersion(
                fetch.source, fetched.commit, archive.digest, manifest.digest, fetched.repository
            )
            fetch.finish(
                FetchStatus.REVIEWED,
                commit=fetched.commit,
                manifest=manifest.as_dict(),
                repository=fetched.repository.as_dict() if fetched.repository else None,
                token=ReviewToken.sign(self.user.pk, reviewed),
            )

        self._run(fetch, review)

    def run_install(self, fetch: Fetch, reviewed: ReviewedVersion) -> None:
        """**Install**'s fetch: stores the plugin when it finds the reviewed version again."""

        def install() -> None:
            plugin = self.install(reviewed)
            fetch.finish(FetchStatus.INSTALLED, plugin_id=plugin.pk)

        self._run(fetch, install)

    def install(self, reviewed: ReviewedVersion) -> Plugin:
        """Fetch the reviewed commit again and store it as the person's plugin.

        Raises :class:`PluginRefusedError` when it isn't the reviewed version, or the person can't hold it anymore.
        """
        try:
            fetched, archive, manifest = self._read(reviewed.source.at(reviewed.commit))
        except PluginRefusedError as refused:
            if refused.reason.code != Code.NOT_FOUND:
                raise
            logger.warning("Could not fetch %s again to install it: %s", reviewed.source.label, refused)
            raise PluginRefusedError(Code.REVIEW_EXPIRED) from refused
        found = ReviewedVersion(reviewed.source, fetched.commit, archive.digest, manifest.digest, fetched.repository)
        if found != reviewed:
            raise PluginRefusedError(Code.REVIEW_EXPIRED)
        with transaction.atomic():
            get_user_model().objects.select_for_update(no_key=True).get(pk=self.user.pk)
            self._check_name(manifest.name)
            self._check_limit()
            archive.store()
            plugin = Plugin.objects.install(self.user, manifest.name, reviewed.source, reviewed.repository)
            plugin.active_version = PluginVersion.objects.create(
                plugin=plugin,
                commit=fetched.commit,
                archive_digest=archive.digest,
                manifest_digest=manifest.digest,
                manifest_data=manifest.as_dict(),
            )
            plugin.save(update_fields=["active_version"])
        return plugin

    @staticmethod
    def _run(fetch: Fetch, work: Callable[[], None]) -> None:
        fetch.begin()
        try:
            work()
        except PluginRefusedError as refused:
            logger.warning("Refused the plugin source %s: %s", fetch.source.label, refused)
            fetch.finish(FetchStatus.REFUSED, reason=refused.reason.as_dict())
        except Exception:
            # Safe to end here: nothing was stored, and the page says the fetch didn't finish.
            logger.exception("Could not fetch the plugin source %s", fetch.source.label)
            fetch.finish(FetchStatus.REFUSED, reason=Reason.of(Code.INTERRUPTED).as_dict())

    def _read(
        self, source: GitSource | ArchiveSource, *, cancelled: Callable[[], bool] = lambda: False
    ) -> tuple[FetchedPlugin, PluginArchive, Manifest]:
        fetcher: SourceFetcher[Any]
        if isinstance(source, ArchiveSource):
            fetcher = ArchiveFetcher(source, cancelled=cancelled)
        else:
            fetcher = PluginFetcher(source, platform=PlatformAccess(self.user), cancelled=cancelled)
        fetched = fetcher.fetch()
        manifest = ManifestReader(
            fetched.files, folder_name=fetched.folder_name, subdirectory=source.subdirectory, check=fetcher.check
        ).read()
        return fetched, PluginArchive.build(fetched.files), manifest

    def _check_name(self, name: str) -> None:
        if Plugin.objects.filter(user=self.user, name=name).exists():
            raise PluginRefusedError(Code.NAME_TAKEN, name=name)

    def _check_limit(self) -> None:
        if Plugin.objects.filter(user=self.user).count() >= settings.MAX_PER_PERSON:
            raise PluginRefusedError(Code.LIMIT_REACHED, max=settings.MAX_PER_PERSON)
