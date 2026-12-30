"""What keeps a plugin's update from running unattended: it sends data to a new place, or it needs a value."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Self
from urllib.parse import urlsplit

from django.utils.functional import cached_property
from django.utils.translation import gettext as _

from plugins.sources import PluginSource
from plugins.user_config import VARIABLE, UnsetOptionError

if TYPE_CHECKING:
    from collections.abc import Mapping

    from plugins.manifest import Manifest
    from plugins.mcp_servers import PluginMcpServer
    from plugins.user_config import UserConfig


@dataclass(frozen=True)
class Origin:
    """Where an MCP server's requests go. One that depends on an option without a value is the plugin's own text."""

    scheme: str
    host: str
    port: int | None = None

    @classmethod
    def of(cls, server: PluginMcpServer, config: UserConfig) -> Self:
        """The origin of ``server`` with the values of ``config``, a sensitive one's included: only to compare."""
        try:
            url = VARIABLE.sub(lambda variable: config.connection_text(variable[2]), server.origin)
            parts = urlsplit(url)
            port = parts.port or PluginSource.DEFAULT_PORTS.get(parts.scheme)
        except UnsetOptionError, ValueError:
            return cls("", server.origin)
        return cls(parts.scheme, parts.hostname or url, port)

    @property
    def netloc(self) -> str:
        if self.port in (None, PluginSource.DEFAULT_PORTS.get(self.scheme)):
            return self.host
        return f"{self.host}:{self.port}"


class UpdateHolds:
    """What an update waits for before it replaces the active version.

    Args:
        active: The active version's manifest.
        active_config: Its options, with the owner's values.
        update: The update's manifest.
        update_config: Its options, with the values they would have.
        is_approved: Whether the owner approved this update.
    """

    def __init__(
        self,
        active: Manifest,
        active_config: UserConfig,
        update: Manifest,
        update_config: UserConfig,
        *,
        is_approved: bool = False,
    ) -> None:
        self._active = active
        self._active_config = active_config
        self._update = update
        self._update_config = update_config
        self._is_approved = is_approved

    @cached_property
    def changes(self) -> list[str]:
        """The changes its owner is asked to approve, a sentence each."""
        return [] if self._is_approved and self.missing else self._all_changes

    @cached_property
    def _all_changes(self) -> list[str]:
        return [*self._server_changes(), *self._exposed_options()]

    @property
    def needs_approval(self) -> bool:
        return not self._is_approved and bool(self._all_changes)

    @property
    def awaits_approval(self) -> bool:
        """Whether its owner is asked to approve it. One that nothing here holds, and that still waits, could not take
        its new name, and approving it tries again."""
        return self.needs_approval or self.is_clear

    @cached_property
    def missing(self) -> list[str]:
        """The update's required options that have no value."""
        return self._update_config.missing

    @property
    def missing_options(self) -> dict[str, Mapping[str, Any]]:
        return {key: self._update_config.options[key] for key in self.missing}

    @property
    def missing_titles(self) -> str:
        return ", ".join(self._update_config.title(key) for key in self.missing)

    @property
    def is_clear(self) -> bool:
        return not self.needs_approval and not self.missing

    def _server_changes(self) -> list[str]:
        changes = []
        before = self._active.servers
        origins = {name: Origin.of(server, self._active_config) for name, server in before.items()}
        received = {(origins[name], key) for name, server in before.items() for key in server.options}
        for name, server in self._update.servers.items():
            origin = Origin.of(server, self._update_config)
            if name not in before:
                changes.append(self._added(name, server))
            elif origin != origins[name]:
                changes.append(self._moved(name, before[name], server))
            else:
                changes += [
                    self._sent(key, name, server)
                    for key in sorted(server.options & self._active.options.keys())
                    if self._update_config.is_sensitive(key) and (origin, key) not in received
                ]
        return changes

    def _moved(self, name: str, before: PluginMcpServer, after: PluginMcpServer) -> str:
        for label in (self._label, self._full_label):
            old, new = label(before, self._active_config), label(after, self._update_config)
            if old != new:
                return _("Moves the MCP server %(server)s from %(old)s to %(new)s") % {
                    "server": name,
                    "old": old,
                    "new": new,
                }
        return _("Changes the address that the MCP server %(server)s connects to") % {"server": name}

    def _added(self, name: str, server: PluginMcpServer) -> str:
        return _("Adds the MCP server %(server)s, which connects to %(host)s") % {
            "server": name,
            "host": self._label(server, self._update_config),
        }

    def _sent(self, key: str, name: str, server: PluginMcpServer) -> str:
        return _("Sends the secret %(option)s to the MCP server %(server)s, which connects to %(host)s") % {
            "option": self._update_config.title(key),
            "server": name,
            "host": self._label(server, self._update_config),
        }

    def _exposed_options(self) -> list[str]:
        return [
            _("Stops treating %(option)s as secret, so its value can reach the agent")
            % {"option": self._update_config.title(key)}
            for key in self._update.options
            if key in self._active.options
            and self._active_config.is_sensitive(key)
            and not self._update_config.is_sensitive(key)
        ]

    @staticmethod
    def _label(server: PluginMcpServer, config: UserConfig) -> str:
        """The host of ``server`` as a page may show it: no sensitive value, and the option's name for one not set."""
        if UpdateHolds._is_shown(server, config):
            return Origin.of(server, config).netloc
        if server.host_option:
            return _("the host you enter in %(option)s") % {"option": config.title(server.host_option)}
        return server.host

    @staticmethod
    def _full_label(server: PluginMcpServer, config: UserConfig) -> str:
        """The scheme, host and port of ``server`` as a page may show them, for two that share a :meth:`_label`."""
        origin = Origin.of(server, config)
        if UpdateHolds._is_shown(server, config) and origin.scheme:
            return f"{origin.scheme}://{origin.netloc}"
        return server.origin

    @staticmethod
    def _is_shown(server: PluginMcpServer, config: UserConfig) -> bool:
        """Whether every option the origin of ``server`` takes has a value that is no secret."""
        options = [variable[2] for variable in VARIABLE.finditer(server.origin)]
        return all(config.has_value(key) and not config.is_sensitive(key) for key in options)
