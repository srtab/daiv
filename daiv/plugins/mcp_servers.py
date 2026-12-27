"""Reads an MCP server a plugin declares, in Claude Code's ``.mcp.json`` format.

DAIV keeps the URL and the headers as the plugin writes them; ``${user_config.*}`` and ``${CLAUDE_PLUGIN_ROOT}`` are
filled only when it connects.
"""

from __future__ import annotations

import re
from collections.abc import Mapping  # noqa: TC003
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Self
from urllib.parse import urlsplit

from core.ssrf import PublicResolver
from plugins.reasons import Code, PartSkippedError
from plugins.user_config import VARIABLE

if TYPE_CHECKING:
    from collections.abc import Callable, Collection


@dataclass(frozen=True)
class PluginMcpServer:
    """How to reach one of a plugin's http or sse MCP servers.

    Args:
        transport: ``http`` or ``sse``.
        url: Its URL, as the plugin writes it.
        headers: Its headers, their values as the plugin writes them.
    """

    transport: str
    url: str
    headers: Mapping[str, str] = field(default_factory=dict)

    _TRANSPORTS = {"http": "http", "streamable-http": "http", "sse": "sse"}
    _REFERENCE = re.compile(r"\$\{([^}]*)\}")
    _HEADER_NAME = re.compile(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+")
    _CONTROL = re.compile(r"[\x00-\x08\x0a-\x1f\x7f\ud800-\udfff]")
    _AUTHORITY = re.compile(r"https?://([^/?#]*)", re.IGNORECASE)
    _HOST_AND_PORT = re.compile(r"(\[[^\]]*\]|[^:]*)(?::.*)?")
    _HOST = re.compile(r"[\w.-]+|[0-9a-f:.]+", re.ASCII)
    _AFTER_URL_OPTION = re.compile(r"(:\d+)?([/?#].*)?", re.DOTALL)
    _NOT_IN_TOOL_NAMES = re.compile(r"[^a-zA-Z0-9_-]")
    TOOL_PREFIX = "mcp__plugin_"
    MAX_NAME_LENGTH = 64
    MAX_URL_LENGTH = 2048
    MAX_HEADER_LENGTH = 8192

    @classmethod
    def read(cls, data: Any, options: Collection[str]) -> Self:
        """The server ``data`` declares, in a plugin that declares ``options``.

        Raises :class:`PartSkippedError` when DAIV can't load it.
        """
        if not isinstance(data, dict):
            raise PartSkippedError(Code.NOT_OBJECT)
        kind = data.get("type")
        if kind is None and "url" in data and "command" not in data:
            raise PartSkippedError(Code.MCP_NO_TYPE)
        if not isinstance(kind, str) or kind not in cls._TRANSPORTS:
            raise PartSkippedError(Code.MCP_TRANSPORT)
        if data.get("headersHelper") is not None:
            raise PartSkippedError(Code.MCP_HEADERS_HELPER)
        server = cls(cls._TRANSPORTS[kind], cls._url(data.get("url")), cls._headers(data.get("headers")))
        server._check_references(options)
        server._check_host()
        return server

    @classmethod
    def tool_name_part(cls, name: str) -> str:
        """``name`` as Claude Code writes it in the names of a server's tools."""
        return cls._NOT_IN_TOOL_NAMES.sub("_", name)

    @classmethod
    def _url(cls, url: Any) -> str:
        if not url:
            raise PartSkippedError(Code.FIELD_MISSING, field="url")
        if not isinstance(url, str):
            raise PartSkippedError(Code.FIELD_STRING, field="url")
        if len(url) > cls.MAX_URL_LENGTH:
            raise PartSkippedError(Code.FIELD_LENGTH, field="url", max=cls.MAX_URL_LENGTH)
        return url

    @classmethod
    def _headers(cls, headers: Any) -> dict[str, str]:
        if headers is None:
            return {}
        if not isinstance(headers, dict):
            raise PartSkippedError(Code.FIELD_OBJECT, field="headers")
        for name, value in headers.items():
            if not cls._HEADER_NAME.fullmatch(name):
                raise PartSkippedError(Code.FIELD_VALUE, field="headers")
            label = f"headers.{name[:200]}"
            if not isinstance(value, str):
                raise PartSkippedError(Code.FIELD_STRING, field=label)
            if len(value) > cls.MAX_HEADER_LENGTH:
                raise PartSkippedError(Code.FIELD_LENGTH, field=label, max=cls.MAX_HEADER_LENGTH)
            if cls._CONTROL.search(value):
                raise PartSkippedError(Code.FIELD_VALUE, field=label)
        return dict(headers)

    def _check_references(self, options: Collection[str]) -> None:
        for text in (self.url, *self.headers.values()):
            for reference in self._REFERENCE.finditer(text):
                variable = VARIABLE.fullmatch(reference[0])
                if variable is None or (variable[2] and variable[2] not in options):
                    name = self._CONTROL.sub("", reference[1])[:200]
                    raise PartSkippedError(Code.MCP_VARIABLE, name=name)

    def _check_host(self) -> None:
        invalid = PartSkippedError(Code.FIELD_URL, field="url")
        # A backslash ends the host for some URL parsers and not for others, so the one shown could be another.
        if any(char.isspace() or char == "\\" for char in self.url) or self._CONTROL.search(self.url):
            raise invalid
        if not self._authority:
            option = VARIABLE.match(self.url)
            if option is None or not option[2] or not self._AFTER_URL_OPTION.fullmatch(self.url[option.end() :]):
                raise invalid
        if self.host_option:
            return
        if not self._HOST.fullmatch(VARIABLE.sub(lambda variable: "x" if variable[2] else "/", self.host)):
            raise invalid
        if "${" not in self._authority:
            try:
                _port = urlsplit(self.url).port
            except ValueError:
                raise invalid from None
        if PublicResolver.refuses_literal(self.host):
            raise PartSkippedError(Code.MCP_ADDRESS)

    @property
    def origin(self) -> str:
        """The scheme, host and port as the plugin writes them: the URL up to its path, or the option that starts it."""
        if match := self._AUTHORITY.match(self.url):
            return match[0]
        option = VARIABLE.match(self.url)
        port = self._AFTER_URL_OPTION.fullmatch(self.url[option.end() :]) if option else None
        return f"{option[0]}{port[1] or ''}" if option and port else self.url

    @property
    def _authority(self) -> str:
        match = self._AUTHORITY.match(self.url)
        return match[1] if match else ""

    @property
    def _host_text(self) -> str:
        match = self._HOST_AND_PORT.fullmatch(self._authority.rpartition("@")[2])
        return match[1] if match else ""

    @property
    def host_option(self) -> str:
        """The option that is the whole host; empty when the plugin itself names the host, or part of it."""
        variable = VARIABLE.fullmatch(self._host_text) if self._authority else VARIABLE.match(self.url)
        return (variable[2] or "") if variable else ""

    @property
    def host(self) -> str:
        """The host as the plugin writes it, with any option that is part of it; empty when an option is all of it."""
        if self.host_option:
            return ""
        host = self._host_text.strip("[]")
        return host if "${" in host else host.lower()

    @property
    def fixed_host(self) -> str:
        """:attr:`host` when no option is part of it, else empty."""
        return "" if "${" in self.host else self.host

    @property
    def options(self) -> set[str]:
        """The options whose values its requests carry, in the URL or a header."""
        texts = (self.url, *self.headers.values())
        return {variable[2] for text in texts for variable in VARIABLE.finditer(text) if variable[2]}

    def leads_to_its_host(self, url: str, fill: Callable[[str], str]) -> bool:
        """Whether ``url``, this server's own after ``fill`` put the option values in, is still on the host a review
        shows: a value elsewhere in it, with an ``@`` or a ``/``, could move it to another."""
        if "\\" in url:
            return False
        if not self._authority:
            return True
        host = urlsplit(f"//{fill(self._host_text)}").hostname if self.host_option else fill(self.host).lower()
        return urlsplit(url).hostname == host
