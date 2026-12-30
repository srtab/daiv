from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING, Annotated, Any, Literal, Protocol

from plugins.conf import settings as plugins_settings
from plugins.manifest import PLUGIN_NAME_MAX_LENGTH
from pydantic import Field, StrictBool, StringConstraints

from mcp_connectors.models import MCPServer

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

logger = logging.getLogger("daiv.mcp_connectors")


class Switchable(Protocol):
    """What a session switches on or off by name: an MCP server's pool entry, or a plugin."""

    @property
    def name(self) -> str: ...

    @property
    def is_default(self) -> bool: ...


@dataclass(frozen=True)
class PoolEntry:
    """One selectable MCP server for a run/schedule selector. ``is_default`` is True for
    ``active`` rows (pre-checked); ``on-demand`` rows render unchecked."""

    name: str
    scope: Literal["global", "user"]
    description: str
    is_default: bool


def pool_from_rows(rows: Sequence[MCPServer]) -> list[PoolEntry]:
    """Project resolved pool rows onto the selector's view of them. Callers that already hold
    the rows (the composer context, the runtime path) go through this instead of re-querying,
    so one read feeds both the catalog they render and the selection they resolve."""
    return [
        PoolEntry(name=row.name, scope=row.scope, description=row.description, is_default=row.is_default)  # ty: ignore[invalid-argument-type]
        for row in rows
    ]


def build_selection_pool(user_id: int | None = None) -> list[PoolEntry]:
    from mcp_connectors.services import deduped_pool_rows

    return pool_from_rows(deduped_pool_rows(user_id))


MAX_SERVER_NAMES = 200
MAX_SERVER_NAME_LENGTH = MCPServer._meta.get_field("name").max_length  # ty: ignore[missing-union-attribute]

McpServerSwitches = Annotated[
    dict[Annotated[str, StringConstraints(min_length=1, max_length=MAX_SERVER_NAME_LENGTH)], StrictBool],
    Field(max_length=MAX_SERVER_NAMES),
]
"""``{server: enabled}`` as API callers send it: ``True`` adds a server to the default set, ``False`` drops one."""

# A page sends every server it lists, those nested under its plugins included.
MAX_SELECTED_SERVERS = 1000

MAX_PLUGIN_NAMES = max(MAX_SERVER_NAMES, 2 * plugins_settings.MAX_PER_PERSON)


def parse_server_switches(raw: object) -> dict[str, bool]:
    """Every MCP server a client's page listed and whether it is on, from its raw ``mcp_servers``. Raises
    ``ValueError``, as :func:`_parse_names` does."""
    return _parse_switches(
        raw,
        field="mcp_servers",
        noun="server",
        max_names=MAX_SELECTED_SERVERS,
        max_length=MAX_SERVER_NAME_LENGTH,  # ty: ignore[invalid-argument-type]
    )


def parse_server_names(raw: object) -> list[str]:
    """The MCP servers a client switched on, from its raw ``mcp_servers`` (:func:`_parse_names`)."""
    return _parse_names(
        raw,
        field="mcp_servers",
        noun="server",
        max_names=MAX_SELECTED_SERVERS,
        max_length=MAX_SERVER_NAME_LENGTH,  # ty: ignore[invalid-argument-type]
    )


def parse_plugin_switches(raw: object) -> dict[str, bool]:
    """Every plugin a client's page listed and whether it is on, from its raw ``plugins``. Raises ``ValueError``, as
    :func:`_parse_names` does."""
    return _parse_switches(
        raw, field="plugins", noun="plugin", max_names=MAX_PLUGIN_NAMES, max_length=PLUGIN_NAME_MAX_LENGTH
    )


def _parse_switches(raw: object, *, field: str, noun: str, max_names: int, max_length: int) -> dict[str, bool]:
    if not isinstance(raw, dict) or not all(isinstance(on, bool) for on in raw.values()):
        raise ValueError(f"{field} must map {noun} names to true or false.")
    _parse_names(list(raw), field=field, noun=noun, max_names=max_names, max_length=max_length)
    return raw


def _parse_names(raw: object, *, field: str, noun: str, max_names: int, max_length: int) -> list[str]:
    """Validate a raw selection payload into a stripped, deduped list of names. Raises ``ValueError`` otherwise so each
    caller can translate it to its own error type (``HttpError`` for the chat endpoint, ``ValidationError`` for the
    run/schedule form).

    Both bounds matter: the count alone leaves each entry unbounded, and every caller here
    parses client-supplied JSON straight into a column ``diff_selection`` will not shrink
    (an unknown name is dropped from the diff, but only after it has been held in memory).
    """
    if not isinstance(raw, list) or not all(isinstance(name, str) for name in raw):
        raise ValueError(f"{field} must be a list of {noun} names.")
    if len(raw) > max_names:
        raise ValueError(f"{field} must name at most {max_names} {noun}s.")
    names = [name.strip() for name in raw]
    if any(not name or len(name) > max_length for name in names):
        raise ValueError(f"{field} entries must be non-empty {noun} names of at most {max_length} characters.")
    return list(dict.fromkeys(names))


def overrides_from_switches(
    switches: dict[str, bool], pool: Sequence[PoolEntry], current: dict | None = None
) -> dict[str, str]:
    """``current`` overrides with ``switches`` applied, as the stored deviations from ``pool``'s defaults.

    Raises ``ValueError`` for a server outside ``pool``: unlike a stored selection, a request naming one is a mistake.
    """
    names = {entry.name for entry in pool}
    if unknown := sorted(set(switches) - names):
        raise ValueError(f"unknown MCP server(s) {unknown}; valid: {sorted(names)}")
    selected = effective_selection(current or {}, pool) | {name for name, on in switches.items() if on}
    return diff_selection(selected - {name for name, on in switches.items() if not on}, pool, current)


OVERRIDE_ON = "on"
OVERRIDE_OFF = "off"


def override_against_default(is_default: bool) -> str:
    """The override that flips a server's default: ``off`` for a default server, ``on`` for an on-demand one."""
    return OVERRIDE_OFF if is_default else OVERRIDE_ON


def default_names(pool: Sequence[Switchable]) -> set[str]:
    return {entry.name for entry in pool if entry.is_default}


def diff_selection(
    selected: set[str], pool: Sequence[Switchable], stored: dict[str, str] | None = None
) -> dict[str, str]:
    """Server-side diff: emit only deviations from the live default set. A name not in ``pool``
    is ignored, so a stale checked box can never store an override for something that vanished.
    A plugin's server keeps its ``stored`` override outside ``pool``, as in :func:`apply_server_switches`."""
    return apply_server_switches({entry.name: entry.name in selected for entry in pool}, pool, stored or {})


def apply_switches(switches: dict[str, bool], pool: Sequence[Switchable], stored: dict[str, str]) -> dict[str, str]:
    """The ``stored`` overrides with ``switches`` applied, as deviations from ``pool``'s defaults. A pool entry that
    ``switches`` doesn't name keeps its stored setting, and so does a name outside ``pool``, such as a plugin that is
    disabled for a while."""
    overrides = dict(stored)
    for entry in pool:
        if entry.name not in switches:
            continue
        if switches[entry.name] == entry.is_default:
            overrides.pop(entry.name, None)
        else:
            overrides[entry.name] = override_against_default(entry.is_default)
    return overrides


def apply_server_switches(
    switches: dict[str, bool], pool: Sequence[Switchable], stored: dict[str, str]
) -> dict[str, str]:
    """:func:`apply_switches` for MCP servers: outside ``pool``, only a plugin's server keeps its stored override, as
    its plugin does."""
    names = {entry.name for entry in pool}
    kept = {
        name: override
        for name, override in stored.items()
        if name in names or name.startswith(MCPServer.PLUGIN_NAME_PREFIX)
    }
    return apply_switches(switches, pool, kept)


def submitted_server_overrides(raw: object, pool: Sequence[Switchable], stored: dict[str, str]) -> dict[str, str]:
    """The overrides an API client's raw ``mcp_servers`` leaves: a map of switches, applied over the ``stored`` ones,
    or, as DAIV 3.0's clients send it, the list of every server that is on. Raises ``ValueError`` on any other."""
    if isinstance(raw, list):
        return diff_selection(set(parse_server_names(raw)), pool, stored)
    return apply_server_switches(parse_server_switches(raw), pool, stored)


def effective_selection(overrides: dict, pool: Sequence[Switchable], *, warn: bool = False) -> set[str]:
    """The effective checked set: the default set with ``diff_selection``'s deviations applied
    (``"off"`` drops a default, ``"on"`` adds a pool entry), guarding ``"on"`` to pool names
    (so a disabled/deleted server's or plugin's stored ``"on"`` self-heals). Inverse of ``diff_selection``.

    ``warn`` logs the two override values that resolve to nothing — a stale ``"on"`` and an
    unrecognized value. Only the runtime path sets it: the display paths re-resolve on every
    page render, where the same warning says nothing new once per navigation."""
    names = {entry.name for entry in pool}
    selected = default_names(pool)
    for name, value in (overrides or {}).items():
        if value == OVERRIDE_OFF:
            selected.discard(name)
        elif value == OVERRIDE_ON:
            if name in names:
                selected.add(name)
            elif warn:
                logger.warning(
                    "The stored switch '%s'='on' names no server or plugin of the pool "
                    "(disabled/deleted/shadowed); dropping it from the selection",
                    name,
                )
        elif warn:
            logger.warning("The stored switch for '%s' has unrecognized value %r; ignoring", name, value)
    return selected


@dataclass(frozen=True)
class PluginSwitchRename:
    """Moves the stored switches of a renamed global plugin and of its MCP servers to its new name. A switch already
    under the new name was for a personal plugin that the renamed one now hides, so it goes, replaced or not."""

    old_name: str
    new_name: str

    def changed(self, stored: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
        """The switch maps in ``stored``, a row's columns or an inbox event's payload, that the rename changes, as they
        are after it."""
        moves = {"plugin_overrides": self._plugins, "mcp_overrides": self._servers, "mcp_switches": self._servers}
        moved = {field: move(stored[field]) for field, move in moves.items() if stored.get(field)}
        return {field: switches for field, switches in moved.items() if switches != stored[field]}

    def _plugins(self, switches: Mapping[str, Any]) -> dict[str, Any]:
        kept = {name: value for name, value in switches.items() if name not in (self.old_name, self.new_name)}
        return kept | ({self.new_name: switches[self.old_name]} if self.old_name in switches else {})

    def _servers(self, switches: Mapping[str, Any]) -> dict[str, Any]:
        """A server that no plugin declares may have the plugin's own name, so only the prefix counts."""
        old, new = MCPServer.plugin_prefix(self.old_name), MCPServer.plugin_prefix(self.new_name)
        kept = {name: value for name, value in switches.items() if not name.startswith((old, new))}
        return kept | {new + name.removeprefix(old): value for name, value in switches.items() if name.startswith(old)}
