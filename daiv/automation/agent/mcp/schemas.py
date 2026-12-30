"""
Pydantic models for MCP (Model Context Protocol) configuration.

This module defines the schema for configuring MCP servers with support for
different transport types (sse, streamable-http) and user-defined MCP servers.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Literal

from pydantic import BaseModel, ConfigDict, Field

from .hidden_values import HiddenValues  # noqa: TC001

if TYPE_CHECKING:
    from langchain_core.tools import BaseTool

PERSONAL_SERVER_KEY = "mcp_personal_server"
"""The metadata key that :meth:`UserMcpServer.is_personal` reads."""


class ToolFilter(BaseModel):
    """Tool filtering configuration for MCP servers."""

    model_config = ConfigDict(populate_by_name=True)

    mode: Literal["allow", "block"] = Field(
        ..., description="Filtering mode - 'allow' to whitelist tools, 'block' to blacklist tools"
    )
    items: list[str] = Field(
        ...,
        validation_alias="list",
        serialization_alias="list",
        description="List of tool names to filter based on the mode",
    )

    def allows(self, name: str) -> bool:
        """Whether ``name``, the raw MCP tool name as the server reports it, passes this
        filter. Single source of truth shared by the runtime tool loader and the
        MCP servers UI so the displayed 'exposed' set can't drift from what the
        agent actually receives."""
        if self.mode == "allow":
            return name in self.items
        return name not in self.items


class UserMcpServer(BaseModel):
    """Runtime DTO for an MCP server whose tools ``list_mcp_tools`` lists.

    Produced from the configured MCP server rows (built-in and custom alike) and also used
    to parse the legacy DAIV MCP-servers JSON config (``MCP_SERVERS_CONFIG_FILE``) during
    the one-shot 0002 import migration. That format shares only the ``mcpServers`` top-level
    key with Claude Code's ``.mcp.json`` — it has no stdio ``command``/``args`` support (``type`` is HTTP/SSE only).

    ``public_only`` lets the client connect only to public addresses; only global servers turn it off. ``personal``
    marks a server that loads only in its owner's runs.

    ``tool_prefix``, on a plugin's server, starts its tools' names in place of the server's name. ``hidden_values`` are
    the secrets in its URL and headers."""

    model_config = ConfigDict(populate_by_name=True)

    type: Literal["sse", "http"]
    url: str = Field(repr=False)
    headers: dict[str, str] | None = Field(None, repr=False)
    tool_filter: ToolFilter | None = Field(None, alias="toolFilter")
    public_only: bool = True
    personal: bool = False
    tool_prefix: str = ""
    hidden_values: HiddenValues | None = Field(None, exclude=True, repr=False)

    @property
    def shown_url(self) -> str:
        """The URL to log."""
        return self.hidden_values.shown_url if self.hidden_values else self.url

    @staticmethod
    def is_personal(tool: BaseTool) -> bool:
        """Whether ``tool`` comes from an MCP server of the person the run acts for."""
        return bool((tool.metadata or {}).get(PERSONAL_SERVER_KEY))

    @staticmethod
    def has(tool: BaseTool) -> bool:
        """Whether ``tool`` comes from any MCP server."""
        return PERSONAL_SERVER_KEY in (tool.metadata or {})


class UserMcpServersConfig(BaseModel):
    """Root model for user-defined MCP servers config file."""

    model_config = ConfigDict(populate_by_name=True)

    mcp_servers: dict[str, UserMcpServer] = Field(default_factory=dict, alias="mcpServers")
