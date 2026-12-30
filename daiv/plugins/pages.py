from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import TYPE_CHECKING, Self
from urllib.parse import urlsplit

from django.contrib import messages
from django.utils.formats import number_format
from django.utils.functional import cached_property
from django.utils.translation import gettext, ngettext
from django.utils.translation import gettext_lazy as _

from plugins.manifest import Manifest, Part, PartKind
from plugins.models import MarketplaceProblem, RefreshState
from plugins.reasons import Code, Reason
from plugins.user_config import VARIABLE, UserConfig

if TYPE_CHECKING:
    from collections.abc import Collection, Iterable

    from accounts.models import User
    from plugins.forms import OptionRow
    from plugins.holds import UpdateHolds
    from plugins.marketplace_listing import Entry
    from plugins.mcp_servers import PluginMcpServer
    from plugins.models import Marketplace, MarketplaceChange, Plugin
    from plugins.platform import RecordedRepository
    from plugins.sources import ArchiveSource, GitSource
    from plugins.updates import SourceRefreshRequest


@dataclass(frozen=True)
class PartGroup:
    kind: PartKind
    parts: list[Part]

    TITLES = {
        PartKind.SKILL: _("Skills"),
        PartKind.COMMAND: _("Commands"),
        PartKind.AGENT: _("Agents"),
        PartKind.HOOKS: _("Hooks"),
        PartKind.MCP_SERVER: _("MCP servers"),
    }

    @property
    def title(self) -> str:
        return str(self.TITLES[self.kind])

    @property
    def count_label(self) -> str:
        count = len(self.parts)
        match self.kind:
            case PartKind.SKILL:
                label = ngettext("%(count)d skill", "%(count)d skills", count)
            case PartKind.COMMAND:
                label = ngettext("%(count)d command", "%(count)d commands", count)
            case PartKind.AGENT:
                label = ngettext("%(count)d agent", "%(count)d agents", count)
            case PartKind.HOOKS:
                label = ngettext("%(count)d hook", "%(count)d hooks", count)
            case _:
                label = ngettext("%(count)d MCP server", "%(count)d MCP servers", count)
        return label % {"count": count}


@dataclass(frozen=True)
class ServerHost:
    """What an MCP server connects to: the host the plugin names, or else the option it comes from, with the host of
    that option's default. A host with options in it comes with the one their defaults make."""

    name: str
    transport: str
    host: str
    option: str
    is_blocked: bool = False
    default_host: str = ""

    @classmethod
    def of(cls, name: str, server: PluginMcpServer, manifest: Manifest, blocked: Collection[str] = ()) -> Self:
        config = UserConfig(manifest.options)
        option = default_host = ""
        if server.host_option:
            option = config.title(server.host_option)
            default_host = cls._host_in(config.default_text(server.host_option))
        elif not server.fixed_host and all(config.has_value(match[2]) for match in VARIABLE.finditer(server.host)):
            default_host = VARIABLE.sub(lambda match: config.default_text(match[2]), server.host).lower()
        return cls(name, server.transport.upper(), server.host, option, server.host in blocked, default_host)

    @staticmethod
    def _host_in(value: str) -> str:
        """The host of ``value``, a whole URL or a host alone."""
        try:
            return urlsplit(value if "://" in value else f"//{value}").hostname or ""
        except ValueError:
            return ""


@dataclass(frozen=True)
class SourceOrigin:
    """The marketplace a plugin comes from, as its **Source** names it.

    Args:
        name: Its name.
        marketplace_id: Its id, to link to; ``None`` once it was removed.
        is_linked: Whether who reads it may open the marketplace.
        asks_for_removals: Whether a review says that the marketplace asks to remove a plugin it stops listing.
    """

    name: str
    marketplace_id: int | None
    is_linked: bool = True
    asks_for_removals: bool = False

    @classmethod
    def of(cls, plugin: Plugin, reader: User) -> Self | None:
        """``plugin``'s; ``None`` when it wasn't installed from a marketplace."""
        if not plugin.is_from_marketplace:
            return None
        return cls(plugin.marketplace_name, plugin.marketplace_id, reader.is_admin)


class MarketplaceChanges:
    """What marketplaces changed without an admin, as the notice on the plugins' list tells it.

    Args:
        changes: The changes no admin has dismissed, the newest first.
    """

    MAX_SHOWN = 5

    def __init__(self, changes: Iterable[MarketplaceChange]) -> None:
        self.rows = list(changes)
        self.count = len(self.rows)
        self.is_folded = self.count > self.MAX_SHOWN

    @property
    def title(self) -> str:
        text = ngettext("A marketplace changed a plugin", "Marketplaces changed %(count)d plugins", self.count)
        return text % {"count": self.count}

    @property
    def ids(self) -> str:
        """What **Dismiss** sends back: a change that comes later isn't in it."""
        return ",".join(str(change.pk) for change in self.rows)


class InstalledPlugins:
    """The plugins installed from a marketplace, as its page, its row and its removal tell them.

    Args:
        marketplace: A marketplace that ``MarketplaceQuerySet.with_plugins`` loaded.
    """

    MAX_NAMES = 5

    def __init__(self, marketplace: Marketplace) -> None:
        self._plugins = list(marketplace.plugins.all())  # ty: ignore[missing-attribute]
        self.count = len(self._plugins)
        self.by_entry = {plugin.marketplace_entry: plugin.pk for plugin in self._plugins}

    @property
    def removal(self) -> str:
        """What removing the marketplace does, for the question before it."""
        if not self._plugins:
            return gettext("You can’t browse it until you add it again. No installed plugin comes from it.")
        text = ngettext(
            "The plugin installed from it stays installed and stops updating: %(names)s. Add it again to resume its "
            "updates.",
            "The %(count)d plugins installed from it stay installed and stop updating: %(names)s. Add it again to "
            "resume their updates.",
            self.count,
        )
        return text % {"count": self.count, "names": self._names}

    @property
    def _names(self) -> str:
        names = ", ".join(plugin.name for plugin in self._plugins[: self.MAX_NAMES])
        others = self.count - self.MAX_NAMES
        return gettext("%(names)s and %(count)d more") % {"names": names, "count": others} if others > 0 else names


@dataclass(frozen=True)
class EntryRow:
    """One entry in a marketplace's listing.

    Args:
        entry: The entry.
        plugin_id: The plugin installed from it, if one is.
        is_named: Whether the entry is the one its name stands for: a later one of the same name isn't, nor is
            one without a name.
        refusal: Why DAIV refused the install an admin has just asked for.
    """

    entry: Entry
    plugin_id: int | None = None
    is_named: bool = True
    refusal: str = ""

    @property
    def problem(self) -> str:
        """Why DAIV can't install it, unless :attr:`refusal` says so already."""
        problem = self.entry.problem
        return "" if problem is None or problem.refusal == self.refusal else str(problem)


class VersionPage:
    """What the review, the plugin's page and its row in the list show of one version.

    Args:
        manifest: The version's manifest.
        source: Where it came from.
        commit: The commit it was fetched at, or the archive's SHA-256.
        repository: The platform repository DAIV fetched it from with its own access.
        blocked_hosts: The MCP servers' hosts that resolved, at the review, to an address DAIV can't connect to.
    """

    def __init__(
        self,
        manifest: Manifest,
        source: GitSource | ArchiveSource,
        commit: str,
        repository: RecordedRepository | None = None,
        blocked_hosts: Collection[str] = (),
    ) -> None:
        self.manifest = manifest
        self.source = source
        self.commit = commit
        self.repository = repository
        self.label = manifest.label(commit)
        self.groups = [PartGroup(kind, parts) for kind in PartGroup.TITLES if (parts := manifest.of_kind(kind))]
        self.servers = [
            ServerHost.of(name, server, manifest, blocked_hosts) for name, server in manifest.servers.items()
        ]

    @classmethod
    def of(cls, plugin: Plugin) -> Self:
        """The page of ``plugin``'s active version."""
        version = plugin.active_version
        source = plugin.source
        if plugin.is_from_marketplace and source.is_pinned:
            # The row follows what a marketplace lists, which may be ahead of the version that runs.
            source = source.at(version.commit)
        return cls(version.manifest, source, version.commit, plugin.repository)

    @property
    def prompt_groups(self) -> list[PartGroup]:
        """The groups of what a run reads as text: the review shows the MCP servers apart, with their hosts."""
        return [group for group in self.groups if group.kind != PartKind.MCP_SERVER]

    @property
    def prompts_line(self) -> str:
        return self._line(self.prompt_groups)

    @property
    def counts_line(self) -> str:
        return self._line(self.groups)

    def loads_line(self, servers: Collection[str]) -> str:
        """:attr:`counts_line` with only the MCP servers named in ``servers``: those the plugin's owner left enabled."""
        groups = [
            PartGroup(group.kind, [part for part in group.parts if self._loads(part, servers)]) for group in self.groups
        ]
        return self._line(group for group in groups if group.parts)

    @staticmethod
    def _loads(part: Part, servers: Collection[str]) -> bool:
        return part.kind != PartKind.MCP_SERVER or part.name in servers

    @staticmethod
    def _line(groups: Iterable[PartGroup]) -> str:
        return " · ".join(group.count_label for group in groups)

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
        with_tools = bool(self.servers)
        if tokens := self.manifest.tokens:
            line = (
                gettext("Its skills add about %(count)s tokens to every request while on, plus its MCP servers’ tools")
                if with_tools
                else gettext("Its skills add about %(count)s tokens to every request while on")
            )
            return line % {"count": number_format(tokens, force_grouping=True)}
        if with_tools:
            return gettext("Its skills add under 100 tokens to every request while on, plus its MCP servers’ tools")
        return gettext("Its skills add under 100 tokens to every request while on")

    def group(self, kind: str) -> PartGroup | None:
        """The group a tab names, or the first."""
        return next((group for group in self.groups if group.kind == kind), self.groups[0] if self.groups else None)


class HeldBanner:
    """What the plugin's page tells its owner about the update that waits for them.

    Args:
        plugin: A plugin with a held version.
        holds: What that version waits for.
        rows: The fields of the values the update misses.
    """

    def __init__(self, plugin: Plugin, holds: UpdateHolds, rows: list[OptionRow]) -> None:
        self.id = plugin.held_version_id
        self.changes = [*self._rename(plugin), *holds.changes]
        self.needs_approval = holds.awaits_approval
        self.rows = rows
        self._missing = holds.missing_titles
        self._names = {
            "version": self.version_label(plugin),
            "plugin": plugin.name,
            "current": str(plugin.active_version),
            "option": self._missing,
        }

    @staticmethod
    def _rename(plugin: Plugin) -> list[str]:
        if not plugin.held_name:
            return []
        return [gettext("Renames %(plugin)s to %(name)s") % {"plugin": plugin.name, "name": plugin.held_name}]

    @staticmethod
    def version_label(plugin: Plugin) -> str:
        """The held version's label, with its commit when the active version has the same one."""
        label = str(plugin.held_version)
        return f"{label} ({plugin.held_version.commit[:12]})" if label == str(plugin.active_version) else label

    @property
    def title(self) -> str:
        if not self.needs_approval:
            title = gettext(
                "%(version)s needs a value for %(option)s before it runs. %(plugin)s keeps running %(current)s."
            )
        elif self._missing:
            title = gettext(
                "%(version)s is waiting for your approval and a value for %(option)s. "
                "%(plugin)s keeps running %(current)s."
            )
        else:
            title = gettext(
                "%(version)s is waiting for your approval. %(plugin)s keeps running %(current)s until you approve."
            )
        return title % self._names

    @property
    def button(self) -> str:
        if not self.needs_approval:
            return gettext("Save and update")
        return gettext("Save and approve update") if self._missing else gettext("Approve update")


class RefreshNews[T: (Plugin, Marketplace)](ABC):
    """What a toast says about how a requested refresh ended.

    Args:
        item: The plugin or marketplace as it is now.
    """

    def __init__(self, item: T) -> None:
        self.item = item

    def refreshed(self, request: SourceRefreshRequest[T]) -> tuple[int, str]:
        """The message's level and its text."""
        failure = self._failure(request)
        if failure is None:
            return self._succeeded(request)
        text = gettext("Couldn’t refresh %(plugin)s: %(reason)s.")
        return messages.ERROR, text % {"plugin": self.item.name, "reason": failure}

    def _failure(self, request: SourceRefreshRequest[T]) -> str | None:
        if self._is_interrupted(request):
            return Reason.of(Code.INTERRUPTED).failure
        match self.item.refresh_problem:
            case RefreshState.FAILED:
                return self.item.refresh_failure
            case RefreshState.ACCESS_LOST:
                return self._access_lost % {"repository": self.item.repository_path}
            case RefreshState.REPOSITORY_CHANGED:
                return gettext("the source now leads to a different repository")
        return None

    def _is_interrupted(self, request: SourceRefreshRequest[T]) -> bool:
        return not request.is_known

    @property
    def _access_lost(self) -> str:
        return gettext("DAIV can no longer read %(repository)s")

    @abstractmethod
    def _succeeded(self, request: SourceRefreshRequest[T]) -> tuple[int, str]:
        """What a refresh that didn't fail found."""

    @property
    def _up_to_date(self) -> str:
        return gettext("%(plugin)s is up to date.") % {"plugin": self.item.name}


class UpdateNews(RefreshNews["Plugin"]):
    """What a toast says about a plugin's update, to its owner."""

    def updated(self, old_name: str) -> str:
        """It runs another version. ``old_name`` is what it was named before the update, which may have renamed it."""
        if old_name != self.item.name:
            return gettext("%(old)s is now %(name)s, on %(version)s. Runs that start from now on use it.") % {
                "old": old_name,
                "name": self.item.name,
                "version": str(self.item.active_version),
            }
        return gettext("Updated %(plugin)s to %(version)s. Runs that start from now on use it.") % {
            "plugin": self.item.name,
            "version": str(self.item.active_version),
        }

    @property
    def held(self) -> str:
        if self._holds.awaits_approval:
            text = gettext("%(plugin)s %(version)s is waiting for your approval.")
        else:
            text = gettext("%(plugin)s %(version)s needs a value for %(option)s.")
        return text % self._held_names

    @property
    def approved(self) -> str:
        """The update was approved and still misses a value."""
        return gettext("Approved. %(version)s still waits for a value for %(option)s.") % self._held_names

    @cached_property
    def _holds(self) -> UpdateHolds:
        return self.item.holds

    @property
    def _held_names(self) -> dict[str, str]:
        return {
            "plugin": self.item.name,
            "version": HeldBanner.version_label(self.item),
            "option": self._holds.missing_titles,
        }

    def _failure(self, request: SourceRefreshRequest[Plugin]) -> str | None:
        plugin = self.item
        if self._is_interrupted(request) or not plugin.is_from_marketplace:
            return super()._failure(request)
        match plugin.refresh_problem:
            case MarketplaceProblem.REMOVED:
                text = gettext("the marketplace %(marketplace)s was removed")
            case MarketplaceProblem.FAILED:
                text = gettext("%(marketplace)s couldn’t refresh, %(reason)s")
            case MarketplaceProblem.STOPPED:
                text = gettext("%(marketplace)s stopped updating")
            case RefreshState.REPOSITORY_CHANGED:
                text = gettext("%(marketplace)s now gets %(plugin)s from a different repository")
            case RefreshState.HOST_CHANGED:
                text = gettext("%(marketplace)s now gets %(plugin)s from a different host")
            case RefreshState.DELISTED:
                text = gettext("%(marketplace)s no longer lists %(plugin)s")
            case RefreshState.ENTRY_UNUSABLE:
                return plugin.entry_problem.removesuffix(".")
            case RefreshState.NAME_TAKEN:
                text = gettext(
                    "%(marketplace)s renamed %(plugin)s to %(name)s, but another global plugin has that name"
                )
            case RefreshState.RENAMED_NOWHERE:
                text = gettext("%(marketplace)s renamed %(plugin)s to a plugin it doesn’t list")
            case _:
                return super()._failure(request)
        return text % {
            "marketplace": plugin.marketplace_name,
            "plugin": plugin.name,
            "name": plugin.taken_name,
            "reason": plugin.refresh_failure,
        }

    def _is_interrupted(self, request: SourceRefreshRequest[Plugin]) -> bool:
        return self.item.is_followed and super()._is_interrupted(request)

    @property
    def _access_lost(self) -> str:
        return gettext("you no longer have access to %(repository)s") if self.item.user else super()._access_lost

    def _succeeded(self, request: SourceRefreshRequest[Plugin]) -> tuple[int, str]:
        if request.has_updated:
            return messages.SUCCESS, self.updated(request.name_before)
        if self.item.held_version is not None:
            return messages.WARNING, self.held
        return messages.SUCCESS, self._up_to_date


class MarketplaceNews(RefreshNews["Marketplace"]):
    """What a toast says about a marketplace, to an admin."""

    def added(self, resumed: int = 0) -> str:
        """The marketplace was added, and brings updates to the ``resumed`` plugins of a removed one again."""
        if resumed:
            text = ngettext(
                "Added %(marketplace)s. Updates resume for %(count)d installed plugin.",
                "Added %(marketplace)s. Updates resume for %(count)d installed plugins.",
                resumed,
            )
            return text % {"marketplace": self.item.name, "count": resumed}
        count = self.item.plugin_count
        text = ngettext(
            "Added %(marketplace)s. It lists %(count)d plugin.",
            "Added %(marketplace)s. It lists %(count)d plugins.",
            count,
        )
        return text % {"marketplace": self.item.name, "count": count}

    @property
    def removed(self) -> str:
        return gettext("Removed %(name)s.") % {"name": self.item.name}

    def _succeeded(self, request: SourceRefreshRequest[Marketplace]) -> tuple[int, str]:
        if installed := len(self.item.plugin_ids):
            text = ngettext(
                "Refreshed %(marketplace)s. DAIV is checking its %(count)d installed plugin now.",
                "Refreshed %(marketplace)s. DAIV is checking its %(count)d installed plugins now.",
                installed,
            )
            return messages.SUCCESS, text % {"marketplace": self.item.name, "count": installed}
        if not request.has_updated:
            return messages.SUCCESS, self._up_to_date
        count = self.item.plugin_count
        text = ngettext(
            "Updated %(marketplace)s’s listing: %(count)d plugin.",
            "Updated %(marketplace)s’s listing: %(count)d plugins.",
            count,
        )
        return messages.SUCCESS, text % {"marketplace": self.item.name, "count": count}
