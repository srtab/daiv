from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Self
from urllib.parse import urlsplit

from django.contrib import messages
from django.utils.formats import number_format
from django.utils.functional import cached_property
from django.utils.translation import gettext, ngettext
from django.utils.translation import gettext_lazy as _

from plugins.manifest import Manifest, Part, PartKind
from plugins.models import RefreshState
from plugins.reasons import Code, Reason
from plugins.user_config import VARIABLE, UserConfig

if TYPE_CHECKING:
    from collections.abc import Collection, Iterable

    from plugins.forms import OptionRow
    from plugins.holds import UpdateHolds
    from plugins.mcp_servers import PluginMcpServer
    from plugins.models import Plugin
    from plugins.platform import RecordedRepository
    from plugins.sources import ArchiveSource, GitSource
    from plugins.updates import RefreshRequest


@dataclass(frozen=True)
class PartGroup:
    kind: PartKind
    parts: list[Part]

    TITLES = {
        PartKind.SKILL: _("Skills"),
        PartKind.COMMAND: _("Commands"),
        PartKind.AGENT: _("Agents"),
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
        return cls(version.manifest, plugin.source, version.commit, plugin.repository)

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
        self.changes = holds.changes
        self.needs_approval = holds.needs_approval
        self.rows = rows
        self._missing = holds.missing_titles
        self._names = {
            "version": self.version_label(plugin),
            "plugin": plugin.name,
            "current": str(plugin.active_version),
            "option": self._missing,
        }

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


class UpdateNews:
    """What a toast says about a plugin's update, to its owner.

    Args:
        plugin: The plugin as it is now.
    """

    def __init__(self, plugin: Plugin) -> None:
        self.plugin = plugin

    @property
    def updated(self) -> str:
        return gettext("Updated %(plugin)s to %(version)s. Runs that start from now on use it.") % {
            "plugin": self.plugin.name,
            "version": str(self.plugin.active_version),
        }

    @property
    def held(self) -> str:
        if self._holds.needs_approval:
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
        return self.plugin.holds

    @property
    def _held_names(self) -> dict[str, str]:
        return {
            "plugin": self.plugin.name,
            "version": HeldBanner.version_label(self.plugin),
            "option": self._holds.missing_titles,
        }

    def refreshed(self, request: RefreshRequest) -> tuple[int, str]:
        """How the refresh the owner asked for ended: the message's level and its text."""
        if not request.is_known and self.plugin.is_followed:
            return self._failed(Reason.of(Code.INTERRUPTED).failure)
        match self.plugin.refresh_state:
            case RefreshState.FAILED:
                return self._failed(self.plugin.refresh_failure)
            case RefreshState.ACCESS_LOST:
                if self.plugin.user:
                    reason = gettext("you no longer have access to %(repository)s")
                else:
                    reason = gettext("DAIV can no longer read %(repository)s")
                return self._failed(reason % {"repository": self.plugin.repository_path})
            case RefreshState.REPOSITORY_CHANGED:
                return self._failed(gettext("the source now leads to a different repository"))
        if request.has_updated:
            return messages.SUCCESS, self.updated
        if self.plugin.held_version is not None:
            return messages.WARNING, self.held
        return messages.SUCCESS, gettext("%(plugin)s is up to date.") % {"plugin": self.plugin.name}

    def _failed(self, reason: str) -> tuple[int, str]:
        text = gettext("Couldn’t refresh %(plugin)s: %(reason)s.")
        return messages.ERROR, text % {"plugin": self.plugin.name, "reason": reason}
