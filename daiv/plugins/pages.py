from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Self

from django.utils.formats import number_format
from django.utils.translation import gettext, ngettext

from plugins.manifest import Manifest, Part, PartKind

if TYPE_CHECKING:
    from plugins.models import Plugin
    from plugins.platform import RecordedRepository
    from plugins.sources import ArchiveSource, GitSource


@dataclass(frozen=True)
class PartGroup:
    kind: PartKind
    parts: list[Part]

    @property
    def title(self) -> str:
        return gettext("Skills") if self.kind == PartKind.SKILL else gettext("Commands")

    @property
    def count_label(self) -> str:
        count = len(self.parts)
        if self.kind == PartKind.SKILL:
            return ngettext("%(count)d skill", "%(count)d skills", count) % {"count": count}
        return ngettext("%(count)d command", "%(count)d commands", count) % {"count": count}


class VersionPage:
    """What the review, the plugin's page and its row in the list show of one version.

    Args:
        manifest: The version's manifest.
        source: Where it came from.
        commit: The commit it was fetched at, or the archive's SHA-256.
        repository: The platform repository DAIV fetched it from with its own access.
    """

    def __init__(
        self,
        manifest: Manifest,
        source: GitSource | ArchiveSource,
        commit: str,
        repository: RecordedRepository | None = None,
    ) -> None:
        self.manifest = manifest
        self.source = source
        self.commit = commit
        self.repository = repository
        self.label = manifest.label(commit)
        self.groups = [
            PartGroup(kind, parts) for kind in (PartKind.SKILL, PartKind.COMMAND) if (parts := manifest.of_kind(kind))
        ]

    @classmethod
    def of(cls, plugin: Plugin) -> Self:
        """The page of ``plugin``'s active version."""
        version = plugin.active_version
        return cls(version.manifest, plugin.source, version.commit, plugin.repository)

    @property
    def counts_line(self) -> str:
        return " · ".join(group.count_label for group in self.groups)

    @property
    def parts_label(self) -> str:
        """The row's one count: of the only kind of part, or of all of them."""
        if len(self.groups) == 1:
            return self.groups[0].count_label
        count = len(self.manifest.parts)
        return ngettext("%(count)d part", "%(count)d parts", count) % {"count": count}

    @property
    def tokens_line(self) -> str:
        if not self.manifest.lists_parts:
            return ""
        if tokens := self.manifest.tokens:
            return gettext("Its skills add about %(count)s tokens to every request while on") % {
                "count": number_format(tokens, force_grouping=True)
            }
        return gettext("Its skills add under 100 tokens to every request while on")

    def group(self, kind: str) -> PartGroup | None:
        """The group a tab names, or the first."""
        return next((group for group in self.groups if group.kind == kind), self.groups[0] if self.groups else None)
