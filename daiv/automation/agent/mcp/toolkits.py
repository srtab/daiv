from __future__ import annotations

import asyncio
import logging
import re
from typing import TYPE_CHECKING, NamedTuple

from .client import build_client, list_tools
from .conf import settings
from .embedded_files import save_embedded_files
from .errors import SOFT_FAILURES, FailureKind, classify

if TYPE_CHECKING:
    from collections.abc import Iterable, Sequence

    from deepagents.backends.protocol import BackendProtocol
    from langchain_core.tools.base import BaseTool

    from automation.agent.mcp.schemas import UserMcpServer

logger = logging.getLogger("daiv.tools")

MAX_TOOL_NAME_LENGTH = 64
_NOT_IN_TOOL_NAMES = re.compile(r"[^a-zA-Z0-9_-]")


class McpListing(NamedTuple):
    tools: list[BaseTool]
    failed: list[str]
    """The names of the servers whose tools could not be listed, which the run goes on without."""


async def _list_server_tools(name: str, server: UserMcpServer) -> list[BaseTool] | None:
    """List, filter and prefix one server's tools; ``None`` when they could not be listed.

    Bounded by ``TOOL_LOAD_TIMEOUT``; no ``Exception`` escapes, so one endpoint can neither freeze nor blank its peers.
    """
    try:
        tools = await asyncio.wait_for(
            list_tools(
                build_client(
                    server.type,
                    server.url,
                    server.headers,
                    public_only=server.public_only,
                    hidden_values=server.hidden_values,
                )
            ),
            timeout=settings.TOOL_LOAD_TIMEOUT,
        )
    except Exception as exc:  # never BaseException: CancelledError must propagate
        failure = classify(exc, server.hidden_values)
        if failure.kinds <= SOFT_FAILURES:
            detail = (
                f"timed out after {settings.TOOL_LOAD_TIMEOUT:g}s"
                if failure.kinds == {FailureKind.TIMEOUT}
                else failure.message
            )
            logger.warning(
                "Failed to load tools from MCP server %r (%s): %s; skipping it", name, server.shown_url, detail
            )
        else:
            logger.error(
                "Error getting tools from MCP server %r (%s): %s; skipping it",
                name,
                server.shown_url,
                failure.message,
                # A traceback prints what its exceptions say, the hidden values included.
                exc_info=server.hidden_values is None,
            )
        return None

    if server.tool_filter is not None:
        tools = [tool for tool in tools if server.tool_filter.allows(tool.name)]
    if server.tool_prefix:
        tools = _name_as_claude_code(tools, server.tool_prefix)
    else:
        for tool in tools:
            tool.name = f"{name}_{tool.name}"
    for tool in tools:
        tool.tags = ["mcp_server"]
        tool.metadata = {**(tool.metadata or {}), "mcp_server": name}
    return tools


def _name_as_claude_code(tools: Sequence[BaseTool], prefix: str) -> list[BaseTool]:
    """``tools`` renamed as Claude Code names a plugin server's; one whose name no model provider takes is left out."""
    named: dict[str, BaseTool] = {}
    for tool in tools:
        name = prefix + _NOT_IN_TOOL_NAMES.sub("_", tool.name)
        if len(name) > MAX_TOOL_NAME_LENGTH:
            logger.warning("Left out the MCP tool %r: its name passes %d characters", name, MAX_TOOL_NAME_LENGTH)
        elif name in named:
            logger.warning("Left out an MCP tool of %r: another one of its server has that name", name)
        else:
            tool.name = name
            named[name] = tool
    return list(named.values())


def _without_shared_names(per_server: Iterable[tuple[str, Sequence[BaseTool]]]) -> list[BaseTool]:
    """Every server's tools, less those an earlier server has one named as: two plugins' prefixes can be the same."""
    owners: dict[str, str] = {}
    kept: list[BaseTool] = []
    for server, tools in per_server:
        for tool in tools:
            owner = owners.setdefault(tool.name, server)
            if owner == server:
                kept.append(tool)
            else:
                logger.warning("Left out the MCP tool %r of %r: %r has one of that name", tool.name, server, owner)
    return kept


async def list_mcp_tools(servers: Sequence[tuple[str, UserMcpServer]]) -> McpListing:
    """List the tools of every ``(name, server)`` pair concurrently; a server that fails to load contributes its name.

    The tools need no workspace yet, so a run lists them while its workspace is still being prepared, then hands them
    to :func:`bind_mcp_tools`.
    """
    if not servers:
        return McpListing([], [])

    logger.debug("Connecting to MCP servers: %s", {name: server.shown_url for name, server in servers})
    per_server = await asyncio.gather(*(_list_server_tools(name, server) for name, server in servers))
    names = [name for name, _ in servers]
    return McpListing(
        tools=_without_shared_names((name, tools or ()) for name, tools in zip(names, per_server, strict=True)),
        failed=[name for name, tools in zip(names, per_server, strict=True) if tools is None],
    )


def bind_mcp_tools(tools: Sequence[BaseTool], backend: BackendProtocol) -> None:
    """Make each of ``tools``, freshly listed by :func:`list_mcp_tools`, save the files its results embed under
    ``backend``."""
    for tool in tools:
        save_embedded_files(tool, backend)
