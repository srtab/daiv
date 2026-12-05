"""Outbound requests to URLs a user or the agent chose: refuse addresses that are not public.

Reading the host text is not enough. A name can resolve to an internal address, numeric spellings such as
``127.1`` or ``2130706433`` parse to one, and a later DNS answer can differ from the one that was checked.
:func:`public_only_transport` resolves the host when each connection opens, refuses it when any answer is not
public, and connects to a vetted address. The URL keeps the name, so the ``Host`` header, TLS SNI and certificate
checks are unchanged, and every new connection is checked again, redirect hops included.

A proxy resolves names itself, so a proxied request can only be checked up front with :func:`aresolve_public`;
stopping DNS rebinding is then the proxy's job. httpx ignores the ``HTTP(S)_PROXY`` environment variables for a
client given its own transport, so a client built on :func:`public_only_transport` always connects directly.
"""

from __future__ import annotations

import contextlib
import socket
from functools import partial
from ipaddress import IPv4Address, IPv6Address, ip_address, ip_network
from typing import TYPE_CHECKING, Any

import anyio.to_thread
import httpcore
import httpcore2

if TYPE_CHECKING:
    import httpx
    import httpx2

_NAT64 = ip_network("64:ff9b::/96")
_CONNECT_ERRORS = (
    OSError,
    httpcore.ConnectError,
    httpcore.ConnectTimeout,
    httpcore2.ConnectError,
    httpcore2.ConnectTimeout,
)


class BlockedAddressError(OSError):
    """``host`` is, or resolves to, ``address``, which is not public."""

    def __init__(self, host: str, address: IPv4Address | IPv6Address) -> None:
        self.host = host
        self.address = address
        # The address stays out of the message: members see it, and it would map internal DNS for them.
        super().__init__(f"Requests to non-public addresses are blocked: {host}")


def is_public_ip(ip: IPv4Address | IPv6Address) -> bool:
    """Whether ``ip`` is globally routable unicast; an IPv4 address embedded in IPv6 is judged as itself."""
    if isinstance(ip, IPv6Address):
        if ip.ipv4_mapped is not None:
            ip = ip.ipv4_mapped
        elif ip in _NAT64:
            ip = IPv4Address(int(ip) & 0xFFFFFFFF)
    if isinstance(ip, IPv6Address) and ip.is_site_local:
        return False
    return ip.is_global and not (ip.is_multicast or ip.is_reserved)


def resolve_public(host: str) -> list[str]:
    """The addresses ``host`` resolves to, in the resolver's order, once every one of them is public.

    Raises :class:`BlockedAddressError` when any is not, and ``socket.gaierror`` when ``host`` does not resolve.
    """
    try:
        addresses = [ip_address(host.rstrip("."))]
    except ValueError:
        try:
            infos = socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)
        except UnicodeError as exc:
            raise socket.gaierror(socket.EAI_NONAME, f"{host!r} is not a valid host name") from exc
        addresses = [ip_address(info[4][0]) for info in infos]
    for address in addresses:
        if not is_public_ip(address):
            raise BlockedAddressError(host, address)
    return list(dict.fromkeys(str(address) for address in addresses))


async def aresolve_public(host: str) -> list[str]:
    return await anyio.to_thread.run_sync(partial(resolve_public, host))


class _PublicOnlyBackend:
    """httpcore (or httpcore2) network backend that resolves and vets the host, then connects to a vetted address."""

    def __init__(self, inner: Any) -> None:
        self._inner = inner

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Any = None,
    ) -> Any:
        *fallbacks, last = await aresolve_public(host)
        connect = partial(
            self._inner.connect_tcp,
            port=port,
            timeout=timeout,
            local_address=local_address,
            socket_options=socket_options,
        )
        for address in fallbacks:
            with contextlib.suppress(*_CONNECT_ERRORS):
                return await connect(address)
        return await connect(last)

    async def sleep(self, seconds: float) -> None:
        await self._inner.sleep(seconds)


def public_only_transport[T: (httpx.AsyncHTTPTransport, httpx2.AsyncHTTPTransport)](transport_cls: type[T]) -> T:
    """A direct ``transport_cls()`` whose every connection goes to a vetted public address."""
    transport = transport_cls()
    pool: Any = transport._pool
    pool._network_backend = _PublicOnlyBackend(pool._network_backend)
    return transport
