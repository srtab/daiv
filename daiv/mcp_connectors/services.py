from __future__ import annotations

import asyncio
import logging
import os
from dataclasses import dataclass
from functools import partial
from typing import TYPE_CHECKING, Any, Literal, TypedDict

from django.db.models import Q
from django.utils import timezone
from django.utils.translation import gettext, ngettext

from asgiref.sync import async_to_sync
from plugins.models import Plugin

from automation.agent.mcp.client import StatusTrackingClient, build_client, list_tools_and_icon, read_only_hint
from automation.agent.mcp.errors import FailureKind, classify
from automation.agent.mcp.schemas import ToolFilter, UserMcpServer
from core.encryption import DecryptionError
from mcp_connectors.models import MCPServer
from mcp_connectors.plugin_servers import PluginServer, PluginServerRows, ServerCantLoadError
from mcp_connectors.selection import effective_selection, pool_from_rows

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence

    from plugins.runs import RunPlugin

    from automation.agent.mcp.hidden_values import HiddenValues

logger = logging.getLogger("daiv.mcp_connectors")

_TEST_CONNECTION_TIMEOUT = 5.0  # seconds


class HeaderEntry(TypedDict, total=False):
    """Stored shape of a single header in ``MCPServer.headers``.

    ``mode`` is ``"literal"`` (``value`` used verbatim) or ``"env_ref"`` (``value``
    is the name of an env var resolved at runtime) — the same two strings as
    ``MCPServer.HeaderMode``, restated as a ``Literal`` because a Django
    ``TextChoices`` can't feed ``typing.Literal``. This narrows the JSON contract
    for readers; it is not enforced upstream (producers return plain ``dict`` and
    the JSON descriptor yields ``Any``), so ``_resolve_header_entries``'s runtime
    ``else`` guard remains the actual enforcement point for an unrecognized mode.
    """

    name: str
    mode: Literal["literal", "env_ref"]
    value: str


def deduped_pool_rows(
    user_id: int | None = None, *, plugins: Sequence[Plugin] | None = None, warn_shadowed: bool = False
) -> list[MCPServer]:
    """Non-``disabled`` servers visible to ``user_id``, name-deduped with GLOBAL winning, then the servers of their
    plugins (``plugins``, or ``PluginQuerySet.pool_for`` when absent), which no other server shadows.

    A user-scoped row whose name matches ANY non-disabled global (active or on-demand) is
    dropped: an admin publishing a name — even on demand — controls it. Order is globals
    then user rows, each sorted by name; the returned rows carry full ``status`` for callers
    to split default vs. opt-in.

    ``warn_shadowed`` logs each dropped personal row. Only the runtime path sets it: the
    display paths (composer menu, run/schedule pickers) run this on every page render,
    where the same warning would say nothing new once per navigation and drown the log it
    is meant to stand out in."""
    scoped = Q(scope=MCPServer.Visibility.GLOBAL)
    if user_id is not None:
        scoped |= Q(scope=MCPServer.Visibility.USER, user_id=user_id)
    # ``Visibility.GLOBAL`` ("global") sorts before ``Visibility.USER`` ("user"), so one ordered query
    # yields the documented globals-then-user-rows order and lets the shadow check run in a
    # single forward pass — every global is seen before the first user row.
    rows = MCPServer.objects.loadable().exclude(source=MCPServer.Source.PLUGIN).filter(scoped).order_by("scope", "name")  # ty: ignore[missing-attribute]

    global_names: set[str] = set()
    pool: list[MCPServer] = []
    for row in rows:
        if row.scope == MCPServer.Visibility.GLOBAL:
            global_names.add(row.name)
        elif row.name in global_names:
            if warn_shadowed:
                logger.warning(
                    "MCP server '%s' (pk=%s, user_id=%s) is shadowed by a non-disabled global server of the "
                    "same name; excluding the user-scoped row",
                    row.name,
                    row.pk,
                    row.user_id,
                )
            continue
        pool.append(row)
    return pool + PluginServerRows.pool(Plugin.objects.pool_for(user_id) if plugins is None else plugins)


@dataclass(frozen=True)
class RuntimeServers:
    """The MCP servers of a run, by name: those to connect to, and those ``skipped`` because they can't load, which the
    run goes on without."""

    servers: list[tuple[str, UserMcpServer]]
    skipped: list[str]

    @property
    def total(self) -> int:
        return len(self.servers) + len(self.skipped)


def build_runtime_servers(
    user_id: int | None = None, overrides: dict | None = None, plugins: Sequence[RunPlugin] = ()
) -> RuntimeServers:
    """Resolve the effective MCP server set for a run and convert each to a ``UserMcpServer`` DTO.

    Default set = the ``active`` rows of the deduped pool (``deduped_pool_rows``). ``overrides``
    (``{name: "on"|"off"}``) deviate from it: ``"off"`` drops a default; ``"on"`` adds a pool entry
    (a stale ``"on"`` for a disabled/deleted/unknown name self-heals to a no-op). Any value other
    than the exact strings ``"on"``/``"off"`` is ignored and logged. Empty/omitted ``overrides``
    reproduce the pure-default behavior. Header resolution and tool-filter conversion are unchanged.

    A plugin's server joins only when its plugin is among ``plugins``, the run's own set, whatever ``overrides`` say.
    """
    run_plugins = {plugin.name: plugin for plugin in plugins}
    rows = deduped_pool_rows(user_id, warn_shadowed=True)
    selected = effective_selection(overrides or {}, pool_from_rows(rows), warn=True)

    out: list[tuple[str, UserMcpServer]] = []
    skipped: list[str] = []
    for row in rows:
        name = row.name
        if name not in selected or (row.is_from_plugin and row.plugin.name not in run_plugins):  # ty: ignore[missing-union-attribute]
            continue
        try:
            out.append((name, _runtime_server(row, run_plugins)))
            continue
        except ServerCantLoadError as exc:
            logger.warning("MCP server '%s' (pk=%s) can't load: %s; skipping", row.name, row.pk, exc)
        except DecryptionError:
            logger.exception("MCP server '%s' (pk=%s) header decryption failed; skipping", row.name, row.pk)
        except Exception:  # noqa: BLE001
            # One bad row must not blank peers; skip and log.
            logger.exception(
                "MCP server '%s' (pk=%s) could not be converted to a runtime DTO; skipping", row.name, row.pk
            )
        skipped.append(name)
    return RuntimeServers(out, skipped)


def _runtime_server(row: MCPServer, run_plugins: Mapping[str, RunPlugin]) -> UserMcpServer:
    if row.is_from_plugin:
        return PluginServer(row, run_plugins[row.plugin.name]).runtime_connection()  # ty: ignore[missing-union-attribute]
    raw_headers = row.headers or []
    if row.scope == MCPServer.Visibility.USER:
        raw_headers = _drop_env_refs(raw_headers, server_name=row.name)
    headers = _resolve_header_entries(raw_headers, server_name=row.name)  # ty: ignore[invalid-argument-type]
    tool_filter = None
    if row.tool_filter_mode != MCPServer.FilterMode.NONE and row.tool_filter_items:
        tool_filter = ToolFilter(mode=row.tool_filter_mode, items=list(row.tool_filter_items))  # ty: ignore[invalid-argument-type]
    return UserMcpServer(
        type=row.transport,  # ty: ignore[invalid-argument-type]
        url=row.url,
        headers=headers or None,
        tool_filter=tool_filter,
        public_only=row.is_user_scoped,
        personal=row.is_user_scoped,
    )


def _drop_env_refs(entries: list[dict], *, server_name: str) -> list[dict]:
    """Remove ``mode="env_ref"`` headers from a user-scoped server's header list.

    ``env_ref`` resolves against the DAIV host's process environment; permitting
    it on a member-owned server would let a member exfiltrate host env vars to a
    URL they control. The form already blocks it — this is defense in depth for a
    row inserted via a raw DB write."""
    kept: list[dict] = []
    for entry in entries:
        if entry.get("mode") == MCPServer.HeaderMode.ENV_REF:
            logger.warning(
                "MCP server '%s' is user-scoped; dropping disallowed env_ref header '%s'",
                server_name,
                entry.get("name"),
            )
            continue
        kept.append(entry)
    return kept


def _resolve_header_entries(entries: list[HeaderEntry] | None, *, server_name: str) -> dict[str, str]:
    """Flatten the stored ``[{name, mode, value}]`` header shape into the
    DTO's ``dict[str, str]``.

    Literal values pass through directly; ``env_ref`` values are resolved via
    ``os.environ``. A missing env var drops that one header (logged) without
    affecting others. An unrecognized ``mode`` also drops the header with a
    warning, so a typo can't silently vanish a header.

    Shared by ``build_runtime_servers`` (runtime) and ``_build_client``
    (test-connection) so resolution and logging cannot drift between them.
    """
    resolved: dict[str, str] = {}
    for entry in entries or []:
        name = entry.get("name")
        mode = entry.get("mode")
        value = entry.get("value", "")
        if not name:
            logger.warning("MCP server '%s' has a header with no name; dropping it", server_name)
            continue
        if mode == MCPServer.HeaderMode.LITERAL:
            resolved[name] = value
        elif mode == MCPServer.HeaderMode.ENV_REF:
            env_value = os.environ.get(value)  # noqa: TID251
            if env_value is None:
                logger.warning(
                    "MCP server '%s' header '%s' references missing env var '%s'; dropping header",
                    server_name,
                    name,
                    value,
                )
                continue
            resolved[name] = env_value
        else:
            logger.warning(
                "MCP server '%s' header '%s' has unrecognized mode %r; dropping header", server_name, name, mode
            )
    return resolved


def _build_client(payload: dict[str, Any]) -> StatusTrackingClient:
    """Build a transient client from a form-shaped payload.

    ``payload`` is ``{"transport": "http"|"sse", "url": str, "headers": [{"name", "mode", "value"}, ...]}``,
    plus an optional ``"public_only": bool``, on when absent. ``mode=env_ref`` values are resolved against
    ``os.environ``; missing ones are dropped (see ``_resolve_header_entries``).
    """
    url = payload.get("url")
    headers = _resolve_header_entries(payload.get("headers"), server_name=url or "test-connection")
    public_only = bool(payload.get("public_only", True))
    return build_client(payload.get("transport"), url, headers or None, public_only=public_only)  # ty: ignore[invalid-argument-type]


async def test_connection(payload: dict[str, Any]) -> dict[str, Any]:
    """Open a transient MCP session against ``payload`` and return either
    ``{ok: True, tools: [...], icon: str | None}`` or ``{ok: False, error: ...}``."""
    return await _probe(partial(_build_client, payload), payload.get("url"))


async def _probe_plugin_server(connection: UserMcpServer) -> dict[str, Any]:
    """:func:`test_connection` for a plugin's server, whose option values stay out of the logs and the error."""
    client = partial(
        build_client,
        connection.type,
        connection.url,
        connection.headers,
        public_only=connection.public_only,
        hidden_values=connection.hidden_values,
    )
    return await _probe(client, connection.shown_url, connection.hidden_values)


async def _probe(
    client: Callable[[], StatusTrackingClient], shown_url: str | None, hidden: HiddenValues | None = None
) -> dict[str, Any]:
    try:
        tools, icon = await asyncio.wait_for(list_tools_and_icon(client()), timeout=_TEST_CONNECTION_TIMEOUT)
    except TimeoutError:
        logger.warning("MCP test_connection timed out for url=%s", shown_url)
        timeout = f"{_TEST_CONNECTION_TIMEOUT:g}"
        return {"ok": False, "error": gettext("Connection timed out after %(seconds)ss") % {"seconds": timeout}}
    except Exception as exc:  # noqa: BLE001 — surface any failure to the UI
        failure = classify(exc, hidden)
        if FailureKind.UNEXPECTED in failure.kinds and failure.shows_traceback:
            logger.exception("MCP test_connection failed unexpectedly for url=%s", shown_url)
        else:
            logger.warning("MCP test_connection failed for url=%s: %s", shown_url, failure.message)
        return {"ok": False, "error": failure.message}
    return {
        "ok": True,
        "tools": [
            {"name": tool.name, "description": tool.description or "", "read_only": read_only_hint(tool)}
            for tool in tools
        ],
        "icon": icon,
    }


def server_health(server: MCPServer) -> dict[str, Any]:
    """Synchronous decryption + env-ref check, no network. Flags rows that
    look loadable but whose headers ``build_runtime_servers`` would skip
    (undecryptable) or partially drop (missing env-ref var), plus literal
    headers that still carry an unexpanded ``${...}`` reference (migration
    0002 imports ``"Bearer ${TOKEN}"``-style headers verbatim because the
    model can't split the literal prefix from the ref — those never expand
    at runtime, so the badge must not report them healthy). A plugin's server is judged by its options instead
    (``PluginServer.problem``)."""
    try:
        raw = server.headers or []
    except DecryptionError:
        return {"ok": False, "reason": gettext("headers cannot be decrypted")}
    if server.is_from_plugin:
        problem = PluginServer.of(server).problem
        return {"ok": problem is None, "reason": problem}
    missing = [
        entry.get("value") or gettext("(empty)")
        for entry in raw
        if entry.get("mode") == MCPServer.HeaderMode.ENV_REF and os.environ.get(entry.get("value") or "") is None  # noqa: TID251
    ]
    if missing:
        return {"ok": False, "reason": gettext("missing env var(s): %(names)s") % {"names": ", ".join(missing)}}
    unexpanded = [
        entry.get("name") or gettext("(unnamed)")
        for entry in raw
        if entry.get("mode") == MCPServer.HeaderMode.LITERAL and "${" in (entry.get("value") or "")
    ]
    if unexpanded:
        reason = ngettext(
            "header with an unexpanded ${...} reference: %(names)s",
            "headers with an unexpanded ${...} reference: %(names)s",
            len(unexpanded),
        )
        return {"ok": False, "reason": reason % {"names": ", ".join(unexpanded)}}
    return {"ok": True, "reason": None}


def exposed_tools(server: MCPServer) -> list[dict[str, Any]]:
    """The tools ``server`` currently exposes to the agent: its persisted
    discovered catalog passed through the configured allow/block filter. Pure
    and network-free — reads only persisted fields (``discovered_tools`` plus
    the tool filter); never probes the network. Mirrors the runtime
    filter (``automation.agent.mcp.toolkits._list_server_tools``) via the
    shared ``ToolFilter.allows`` predicate so the two cannot drift."""
    discovered = server.discovered_tools or []
    if server.tool_filter_mode == MCPServer.FilterMode.NONE:
        return discovered
    tool_filter = ToolFilter(mode=server.tool_filter_mode, items=list(server.tool_filter_items or []))  # ty: ignore[invalid-argument-type]
    return [tool for tool in discovered if tool_filter.allows(tool.get("name", ""))]


def sync_discovered_tools(server: MCPServer) -> dict[str, Any]:
    """Probe ``server`` and persist its tool catalog. The single place that
    *persists* a server's discovered catalog (wrapping ``test_connection`` —
    which ``MCPServerTestView`` also calls directly for the un-persisted
    "Test connection" button).

    Wraps ``test_connection`` directly so a server that genuinely exposes zero
    tools (``ok=True, tools=[]``) is recorded as synced, while an unreachable
    server (``ok=False``) or undecryptable headers leave the previous snapshot
    and timestamp untouched — a transient failure never wipes known-good data.
    Returns ``{"ok": True, "count": n}`` on success or ``{"ok": False, "error":
    str}`` otherwise."""
    try:
        if server.is_from_plugin:
            result = async_to_sync(_probe_plugin_server)(PluginServer.of(server).runtime_connection())
        else:
            result = async_to_sync(test_connection)(_stored_payload(server))
    except ServerCantLoadError as exc:
        return {"ok": False, "error": str(exc)}
    except DecryptionError:
        logger.warning("Cannot sync tools for %r: header decryption failed.", server.name)
        return {"ok": False, "error": gettext("headers cannot be decrypted")}
    if not result.get("ok"):
        return {"ok": False, "error": result.get("error")}
    server.discovered_tools = result["tools"]
    server.icon = result.get("icon") or ""
    server.tools_synced_at = timezone.now()
    server.save(update_fields=["discovered_tools", "icon", "tools_synced_at", "modified"])
    return {"ok": True, "count": len(result["tools"])}


def _stored_payload(server: MCPServer) -> dict[str, Any]:
    return {
        "transport": server.transport,
        "url": server.url,
        "headers": server.headers or [],
        "public_only": server.is_user_scoped,
    }
