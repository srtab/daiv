"""Adds a marketplace for the admins, keeps its listing on its repository's latest commit, and removes it.

Each successful refresh queues one of every plugin installed from it (:mod:`plugins.marketplace_updates`). Removing it
stops their updates, and adding the same repository again resumes them.

A worker fetches the repository and reads its ``marketplace.json``; nothing it names runs or installs. A refresh that
fails or stops leaves the last listing as it is.
"""

from __future__ import annotations

import logging
from dataclasses import replace
from typing import TYPE_CHECKING, Any, cast

from django.db import transaction
from django.utils import timezone

from codebase.clients.addresses import PlatformAddresses
from plugins.conf import settings
from plugins.marketplace_listing import Listing, ReservedNames
from plugins.models import Marketplace, MarketplaceProblem, Plugin, PluginScope, RefreshState
from plugins.platform import InstallerAccess
from plugins.reasons import Code, PluginRefusedError, Reason
from plugins.services import Fetch, FetchStatus, PluginService
from plugins.sources import MarketplaceFetcher, SourceUnchangedError
from plugins.updates import FollowedAccess, SourceKey, SourceRefreshRequest

if TYPE_CHECKING:
    from django.tasks import Task

    from accounts.models import User
    from plugins.sources import FetchedMarketplace, GitSource

logger = logging.getLogger("daiv.plugins")


class MarketplaceService:
    """Adds and removes marketplaces for one admin.

    Args:
        user: Who acts.
    """

    def __init__(self, user: User) -> None:
        self.user = user

    def start_add(self, source: GitSource) -> Fetch:
        """Fetch ``source`` in a worker, and add the marketplace it holds.

        Raises :class:`PluginRefusedError` when the site holds as many marketplaces as it may, or the person has a
        fetch going.
        """
        from plugins.tasks import add_marketplace_task

        self._check_limit()
        fetch = Fetch.start(self.user.pk, source)
        fetch.enqueue(add_marketplace_task)
        return fetch

    def run_add(self, fetch: Fetch) -> None:
        """The worker's part: stores the marketplace, unless the person cancelled or is no longer an admin by then."""

        source = cast("GitSource", fetch.source)

        def add() -> None:
            fetched = MarketplaceFetcher(
                source, platform=InstallerAccess(self.user), cancelled=fetch.is_cancelled
            ).fetch()
            listing = Listing.read(fetched.document)
            if ReservedNames.refuses(listing.name, source):
                raise PluginRefusedError(Code.RESERVED_NAME, name=listing.name)
            marketplace, resumed = self._store(fetch, source, fetched, listing)
            fetch.finish(FetchStatus.ADDED, marketplace_id=marketplace.pk, name=marketplace.name, resumed=resumed)

        fetch.run(add, interrupted=Code.MARKETPLACE_INTERRUPTED)

    @staticmethod
    def remove(marketplace: Marketplace) -> None:
        """Delete ``marketplace``. Its plugins stay, with where its repository is now, to add it from again."""
        with transaction.atomic():
            # An install holds this lock until its plugin is stored, so the delete detaches that plugin too.
            locked = Marketplace.objects.without_documents().select_for_update().filter(pk=marketplace.pk).first()
            if locked is None:
                return
            plugin_ids = locked.plugin_ids
            source_id = SourceKey.of_marketplace(locked).id
            if (url := locked.url_on(PlatformAddresses.connected())) != locked.url:
                Plugin.objects.filter(marketplace=locked).update(marketplace_url=url)
            locked.delete()
        if plugin_ids:
            logger.warning(
                "The plugins %s stopped following the marketplace source %s: %s",
                plugin_ids,
                source_id,
                MarketplaceProblem.REMOVED.value,
            )

    def _store(
        self, fetch: Fetch, source: GitSource, fetched: FetchedMarketplace, listing: Listing
    ) -> tuple[Marketplace, int]:
        """The marketplace, and how many plugins of a removed one it brings updates to again."""
        with transaction.atomic():
            if PluginService(self.user).lock_owner(PluginScope.GLOBAL) != PluginScope.GLOBAL:
                raise PluginRefusedError(Code.NOT_ADMIN)
            if fetch.is_cancelled():
                raise PluginRefusedError(Code.CANCELLED)
            self._check_name(listing.name)
            self._check_limit()
            now = timezone.now()
            marketplace = Marketplace.objects.create(
                name=listing.name,
                url=source.url,
                ref=source.ref,
                document=listing.document,
                commit=fetched.commit,
                plugin_count=listing.plugin_count,
                checked_at=now,
                refreshed_at=now,
                **Marketplace.recorded(fetched.repository),
            )
            return marketplace, Plugin.objects.resume(marketplace)

    @staticmethod
    def _check_name(name: str) -> None:
        if existing := Marketplace.objects.without_documents().filter(name=name).first():
            raise PluginRefusedError(Code.MARKETPLACE_NAME_TAKEN, name=name, source=existing.source.label)

    @staticmethod
    def _check_limit() -> None:
        if Marketplace.objects.count() >= settings.MAX_MARKETPLACES:
            raise PluginRefusedError(Code.MARKETPLACE_LIMIT_REACHED, max=settings.MAX_MARKETPLACES)


class MarketplaceRefresh:
    """One refresh of a marketplace's listing. A marketplace removed meanwhile stays removed.

    Args:
        marketplace_id: The marketplace.
    """

    def __init__(self, marketplace_id: int) -> None:
        self._marketplace_id = marketplace_id

    def run(self) -> None:
        marketplace = Marketplace.objects.without_documents().filter(pk=self._marketplace_id).first()
        if marketplace is None:
            return
        access = FollowedAccess(marketplace.url, marketplace.repository)
        try:
            if state := self._stopped(marketplace, access):
                self._stop(marketplace, state)
                return
            changes = self._changes(marketplace, access)
            self._settle(access, **changes)
            self._queue_plugins(marketplace, is_changed=bool(changes) or marketplace.needs_attention)
        except PluginRefusedError as refused:
            self._fail(marketplace, refused.reason)
        except Exception:
            # Safe to end here: the marketplace keeps its listing, and the next refresh tries again.
            logger.exception("Could not refresh the marketplace source %s", SourceKey.of_marketplace(marketplace).id)
            self._fail(marketplace, Reason.of(Code.INTERRUPTED))

    @staticmethod
    def _stopped(marketplace: Marketplace, access: FollowedAccess) -> RefreshState | None:
        return access.stopped(marketplace.repository_path, None) if marketplace.repository else None

    @staticmethod
    def _changes(marketplace: Marketplace, access: FollowedAccess) -> dict[str, Any]:
        """The fields a new commit changes; none when there is no new one.

        Raises :class:`PluginRefusedError` when the marketplace can't take its listing.
        """
        try:
            fetched = MarketplaceFetcher(marketplace.source, platform=access, known_commit=marketplace.commit).fetch()
        except SourceUnchangedError:
            return {}
        listing = Listing.read(fetched.document)
        if listing.name != marketplace.name:
            raise PluginRefusedError(Code.MARKETPLACE_RENAMED, name=listing.name)
        return {"document": listing.document, "commit": fetched.commit, "plugin_count": listing.plugin_count}

    def _settle(self, access: FollowedAccess, **fields: Any) -> None:
        """Record that the listing is the one of the source's latest commit."""
        if access.found is not None:
            fields["repository_path"] = access.found.slug
        self._record("", None, refreshed_at=timezone.now(), **fields)

    @staticmethod
    def _queue_plugins(marketplace: Marketplace, *, is_changed: bool) -> None:
        """Queue a refresh of each plugin installed from the marketplace. One already going may have read the
        marketplace as it was before it changed, so it stands in only when nothing did."""
        from plugins.tasks import refresh_marketplace_plugin_task

        task = replace(refresh_marketplace_plugin_task, dedup=not is_changed)
        for plugin_id in marketplace.plugin_ids:
            task.enqueue(plugin_id=plugin_id)

    def _stop(self, marketplace: Marketplace, state: RefreshState) -> None:
        if state != marketplace.refresh_state:
            logger.error(
                "The marketplace source %s of the plugins %s stopped being followed: %s",
                SourceKey.of_marketplace(marketplace).id,
                marketplace.plugin_ids,
                state.value,
            )
        self._record(state, None)

    def _fail(self, marketplace: Marketplace, reason: Reason) -> None:
        logger.error(
            "Could not refresh the marketplace source %s of the plugins %s: %s",
            SourceKey.of_marketplace(marketplace).id,
            marketplace.plugin_ids,
            reason.code.value,
        )
        self._record(RefreshState.FAILED, reason.as_dict())

    def _record(self, state: str, reason: dict[str, Any] | None, **fields: Any) -> None:
        Marketplace.objects.filter(pk=self._marketplace_id).update(
            refresh_state=state, refresh_reason=reason, checked_at=timezone.now(), **fields
        )


class MarketplaceRefreshRequest(SourceRefreshRequest[Marketplace]):
    """An admin's **Refresh** of one marketplace."""

    KEY = "plugins:marketplace-refresh"

    @property
    def version(self) -> str:
        return self.item.commit

    def _task(self) -> tuple[Task, dict[str, Any]]:
        from plugins.tasks import refresh_marketplace_task

        return refresh_marketplace_task, {"marketplace_id": self.item.pk}
