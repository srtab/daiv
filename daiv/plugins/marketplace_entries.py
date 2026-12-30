"""The marketplace entry a plugin is installed from, as the marketplace lists it when it is read."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Self

from codebase.clients.addresses import PlatformAddresses
from plugins.marketplace_listing import Listing
from plugins.models import Marketplace
from plugins.reasons import Code, PluginRefusedError
from plugins.sources import ArchiveSource, GitSource

if TYPE_CHECKING:
    from collections.abc import Mapping

    from plugins.marketplace_listing import Entry


@dataclass(frozen=True)
class EntryOrigin:
    """Names the entry a review is of.

    Args:
        marketplace_id: Its marketplace.
        marketplace: That marketplace's name, which outlives it.
        entry: The entry's name.
    """

    marketplace_id: int
    marketplace: str
    entry: str

    @classmethod
    def of(cls, data: Mapping[str, Any] | None) -> Self | None:
        """The entry that a fetch's state, or a reviewed version, is of; ``None`` when it is of none."""
        origin = data.get("origin") if data else None
        return cls(**origin) if origin else None


class ListedPlugin:
    """A plugin DAIV can install from a marketplace, as of one reading of its listing.

    Args:
        marketplace: The marketplace.
        entry: Its usable entry.
    """

    def __init__(self, marketplace: Marketplace, entry: Entry) -> None:
        self.marketplace = marketplace
        self.entry = entry
        self.origin = EntryOrigin(marketplace.pk, marketplace.name, entry.name)
        platform = PlatformAddresses.connected()
        self.source = entry.source(GitSource(marketplace.url_on(platform), marketplace.commit), platform)

    @classmethod
    def read(cls, origin: EntryOrigin, *, lock: bool = False) -> Self:
        """What ``origin`` names now; ``lock`` keeps the marketplace as it is until the transaction ends.

        Raises :class:`PluginRefusedError` when the marketplace was removed, no longer lists it, or lists it in a way
        DAIV can't install.
        """
        marketplaces = Marketplace.objects.select_for_update(no_key=True) if lock else Marketplace.objects.all()
        marketplace = marketplaces.filter(pk=origin.marketplace_id).first()
        if marketplace is None:
            raise PluginRefusedError(Code.MARKETPLACE_GONE, name=origin.marketplace)
        return cls.of(marketplace, origin.entry)

    @classmethod
    def of(cls, marketplace: Marketplace, name: str) -> Self:
        """What ``marketplace`` lists as ``name``.

        Raises :class:`PluginRefusedError` when it lists no such plugin, or lists it in a way DAIV can't install.
        """
        entry = Listing(marketplace.document).by_name.get(name)
        if entry is None:
            raise PluginRefusedError(Code.ENTRY_GONE, marketplace=marketplace.name, plugin=name)
        return cls.usable(marketplace, entry)

    @classmethod
    def usable(cls, marketplace: Marketplace, entry: Entry) -> Self:
        """The plugin that ``marketplace`` lists with ``entry``.

        Raises :class:`PluginRefusedError` when DAIV can't install it.
        """
        if entry.problem is not None:
            raise PluginRefusedError(entry.problem.code, **entry.problem.params)
        return cls(marketplace, entry)

    @property
    def recorded(self) -> dict[str, Any]:
        """The fields a plugin installed from the entry keeps of it."""
        return self.marketplace.recorded_for(self.entry.name) | {"entry_digest": self.entry.digest}

    def is_at(self, source: GitSource | ArchiveSource) -> bool:
        """Whether the entry still leads to ``source``'s repository and folder, or to that archive. Another commit of
        the repository counts as the same place."""
        if isinstance(self.source, ArchiveSource) or isinstance(source, ArchiveSource):
            return self.source == source
        return (self.source.repository, self.source.subdirectory) == (source.repository, source.subdirectory)

    def check_unchanged(self) -> None:
        """Lock the marketplace until the transaction ends.

        Raises :class:`PluginRefusedError` when it no longer lists the plugin as this reading does.
        """
        current = self.read(self.origin, lock=True)
        if not current.is_at(self.source) or current._fields != self._fields:
            raise PluginRefusedError(Code.REVIEW_EXPIRED)

    @property
    def _fields(self) -> dict[str, object]:
        return {name: value for name, value in self.entry.data.items() if name != "source"}
