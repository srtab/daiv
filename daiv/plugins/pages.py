from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Self
from urllib.parse import urlsplit

from django.utils.formats import number_format
from django.utils.translation import gettext, ngettext
from django.utils.translation import gettext_lazy as _

from plugins.manifest import Manifest, Part, PartKind
from plugins.user_config import VARIABLE, UserConfig

if TYPE_CHECKING:
    from collections.abc import Collection, Iterable

    from plugins.mcp_servers import PluginMcpServer
    from plugins.models import Plugin
    from plugins.platform import RecordedRepository
    from plugins.sources import ArchiveSource, GitSource


@dataclass(frozen=True)
class PartGroup:
    kind: PartKind
    parts: list[Part]

    TITLES = {PartKind.SKILL: _("Skills"), PartKind.COMMAND: _("Commands"), PartKind.MCP_SERVER: _("MCP servers")}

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
