"""Fake DNS and sockets for driving real httpx/httpx2 clients without touching the network.

``FakeDNS`` answers ``socket.getaddrinfo`` for the names it holds. Only numeric spellings and ``localhost``, which
never leave the machine, reach the real resolver; any other name does not resolve.

``FakeNetwork`` replaces httpcore's (and httpcore2's) default socket backend: it records where each connection
went and answers with queued HTTP responses.
"""

from __future__ import annotations

import socket
from ipaddress import ip_address
from typing import TYPE_CHECKING

import anyio

if TYPE_CHECKING:
    import pytest

_REAL_GETADDRINFO = socket.getaddrinfo


class FakeDNS:
    def __init__(self) -> None:
        self._answers: dict[str, list[list[str]]] = {}
        self._unresolvable: set[str] = set()
        self.lookups: list[str] = []

    def add(self, name: str, *answers: str | list[str]) -> None:
        """Answer ``name`` with ``answers`` in turn, one per lookup, repeating the last: two answers model rebinding."""
        self._answers[name] = [[answer] if isinstance(answer, str) else answer for answer in answers]

    def unresolvable(self, name: str) -> None:
        self._unresolvable.add(name)

    def getaddrinfo(self, host, port, family=0, type=0, proto=0, flags=0):  # noqa: A002
        name = host.decode() if isinstance(host, bytes) else host
        name.encode("idna")
        if name in self._unresolvable:
            self.lookups.append(name)
            raise socket.gaierror(socket.EAI_NONAME, "Name or service not known")
        if name not in self._answers:
            if _resolves_locally(name):
                return _REAL_GETADDRINFO(host, port, family, type, proto, flags)
            self._unresolvable.add(name)
            return self.getaddrinfo(host, port, family, type, proto, flags)
        self.lookups.append(name)
        rounds = self._answers[name]
        addresses = rounds.pop(0) if len(rounds) > 1 else rounds[0]
        return [_addrinfo(address, port) for address in addresses]

    def install(self, monkeypatch: pytest.MonkeyPatch) -> FakeDNS:
        monkeypatch.setattr(socket, "getaddrinfo", self.getaddrinfo)
        return self


def _resolves_locally(name: str) -> bool:
    if name == "localhost":
        return True
    try:
        socket.inet_aton(name)
    except OSError:
        try:
            ip_address(name)
        except ValueError:
            return False
    return True


def _addrinfo(address: str, port):
    if ip_address(address).version == 6:
        return (socket.AF_INET6, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", (address, port, 0, 0))
    return (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", (address, port))


def http_response(status: int = 200, headers: dict[str, str] | None = None, body: bytes = b"ok") -> bytes:
    lines = [f"HTTP/1.1 {status} X"]
    lines += [f"{name}: {value}" for name, value in {"Content-Length": str(len(body)), **(headers or {})}.items()]
    return "\r\n".join(lines).encode() + b"\r\n\r\n" + body


class FakeConnection:
    def __init__(self, host: str, port: int, response: bytes) -> None:
        self.host = host
        self.port = port
        self.server_hostname: str | None = None
        self.sent = bytearray()
        self._response = response

    def header(self, name: str) -> str | None:
        head = bytes(self.sent).split(b"\r\n\r\n", 1)[0].decode()
        for line in head.split("\r\n")[1:]:
            key, _, value = line.partition(":")
            if key.strip().lower() == name.lower():
                return value.strip()
        return None

    async def read(self, max_bytes: int, timeout: float | None = None) -> bytes:
        chunk, self._response = self._response[:max_bytes], self._response[max_bytes:]
        return chunk

    async def write(self, buffer: bytes, timeout: float | None = None) -> None:
        self.sent += buffer

    async def aclose(self) -> None:
        pass

    async def start_tls(self, ssl_context, server_hostname: str | None = None, timeout: float | None = None):
        self.server_hostname = server_hostname
        return self

    def get_extra_info(self, info: str):
        return None


class FakeNetwork:
    def __init__(self) -> None:
        self.connections: list[FakeConnection] = []
        self._responses: list[bytes] = []
        self._refused: set[str] = set()
        self._black_holes: set[str] = set()

    def respond(self, status: int = 200, headers: dict[str, str] | None = None, body: bytes = b"ok") -> None:
        """Queue the response for the next connection; once the queue is empty connections answer ``200 ok``."""
        self._responses.append(http_response(status, headers, body))

    def refuse(self, host: str) -> None:
        self._refused.add(host)

    def black_hole(self, host: str) -> None:
        """Connections to ``host`` hang until their timeout runs out."""
        self._black_holes.add(host)

    async def connect_tcp(self, host, port, timeout=None, local_address=None, socket_options=None):
        if host in self._refused:
            raise ConnectionRefusedError(f"connection to {host} refused")
        if host in self._black_holes:
            await anyio.sleep(timeout if timeout is not None else 3600)
            raise TimeoutError(f"connection to {host} timed out")
        connection = FakeConnection(host, port, self._responses.pop(0) if self._responses else http_response())
        self.connections.append(connection)
        return connection

    async def connect_unix_socket(self, path, timeout=None, socket_options=None):
        raise NotImplementedError

    async def sleep(self, seconds: float) -> None:
        pass

    def install(self, monkeypatch: pytest.MonkeyPatch) -> FakeNetwork:
        for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY"):
            monkeypatch.delenv(name, raising=False)
            monkeypatch.delenv(name.lower(), raising=False)
        monkeypatch.setattr("httpcore._async.connection_pool.AutoBackend", lambda: self)
        monkeypatch.setattr("httpcore2._async.connection_pool.AutoBackend", lambda: self)
        return self
