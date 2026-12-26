from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING, NamedTuple

from .client import build_client, list_tools
from .conf import settings
from .embedded_files import save_embedded_files
from .errors import SOFT_FAILURES, FailureKind, classify
from .schemas import PERSONAL_SERVER_KEY

if TYPE_CHECKING:
    from collections.abc import Sequence

    from deepagents.backends.protocol import BackendProtocol
    from langchain_core.tools.base import BaseTool

    from automation.agent.mcp.schemas import UserMcpServer

logger = logging.getLogger("daiv.tools")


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
            list_tools(build_client(server.type, server.url, server.headers, public_only=server.public_only)),
            timeout=settings.TOOL_LOAD_TIMEOUT,
        )
    except Exception as exc:  # never BaseException: CancelledError must propagate
        failure = classify(exc)
        if failure.kinds <= SOFT_FAILURES:
            detail = (
                f"timed out after {settings.TOOL_LOAD_TIMEOUT:g}s"
                if failure.kinds == {FailureKind.TIMEOUT}
                else failure.message
            )
            logger.warning("Failed to load tools from MCP server %r (%s): %s; skipping it", name, server.url, detail)
        else:
            logger.exception("Error getting tools from MCP server %r (%s); skipping it", name, server.url)
        return None

    if server.tool_filter is not None:
        tools = [tool for tool in tools if server.tool_filter.allows(tool.name)]
    for tool in tools:
        tool.name = f"{name}_{tool.name}"
        tool.tags = ["mcp_server"]
        tool.metadata = {**(tool.metadata or {}), "mcp_server": name, PERSONAL_SERVER_KEY: server.personal}
    return tools


async def list_mcp_tools(servers: Sequence[tuple[str, UserMcpServer]]) -> McpListing:
    """List the tools of every ``(name, server)`` pair concurrently; a server that fails to load contributes its name.

    The tools need no workspace yet, so a run lists them while its workspace is still being prepared, then hands them
    to :func:`bind_mcp_tools`.
    """
    if not servers:
        return McpListing([], [])

    logger.debug("Connecting to MCP servers: %s", {name: server.url for name, server in servers})
    per_server = await asyncio.gather(*(_list_server_tools(name, server) for name, server in servers))
    return McpListing(
        tools=[tool for tools in per_server for tool in tools or ()],
        failed=[name for (name, _), tools in zip(servers, per_server, strict=True) if tools is None],
    )


def bind_mcp_tools(tools: Sequence[BaseTool], backend: BackendProtocol) -> None:
    """Make each of ``tools``, freshly listed by :func:`list_mcp_tools`, save the files its results embed under
    ``backend``."""
    for tool in tools:
        save_embedded_files(tool, backend)
