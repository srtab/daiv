"""Outbound requests to URLs a user or the agent chose: refuse addresses that are not public.

Reading the host text is not enough. A name can resolve to an internal address, numeric spellings such as
``127.1`` or ``2130706433`` parse to one, and a later DNS answer can differ from the one that was checked.
:func:`public_only_transport` resolves the host when each connection opens, refuses it when any answer is not
public, and connects to a vetted address. The URL keeps the name, so the ``Host`` header, TLS SNI and certificate
checks are unchanged, and every new connection is checked again, redirect hops included. Names reserved for local
use (``localhost``, ``.local``, ``.internal``, ``home.arpa``, ...) are refused without a lookup.

A proxy resolves names itself, so a proxied request can only be checked before it is sent; stopping DNS rebinding is
then the proxy's job. :func:`public_only_client_options` keeps the ``HTTP(S)_PROXY``, ``ALL_PROXY`` and ``NO_PROXY``
routes httpx would take from the environment, checking each proxied request and pinning every direct one.
"""

from __future__ import annotations

import contextlib
import socket
from functools import partial
from ipaddress import IPv4Address, IPv6Address, ip_address, ip_network
from typing import Any

import anyio
import anyio.to_thread
import httpcore
import httpcore2
import httpx
import httpx._utils
import httpx2
import httpx2._utils

_NAT64 = ip_network("64:ff9b::/96")
_LOCAL_USE_SUFFIXES = ("localhost", "local", "localdomain", "internal", "home.arpa")
_CONNECT_ERRORS = (
    OSError,
    httpcore.ConnectError,
    httpcore.ConnectTimeout,
    httpcore2.ConnectError,
    httpcore2.ConnectTimeout,
)


class BlockedAddressError(OSError):
    """``host`` is, or resolves to, ``address``, which is not public; ``address`` is ``None`` for a local-use name."""

    def __init__(self, host: str, address: IPv4Address | IPv6Address | None) -> None:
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
    name = host.rstrip(".").lower()
    if any(name == suffix or name.endswith(f".{suffix}") for suffix in _LOCAL_USE_SUFFIXES):
        raise BlockedAddressError(host, None)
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


async def aresolve_public(host: str, *, timeout: float | None = None) -> list[str]:
    """:func:`resolve_public` in a worker thread; ``TimeoutError`` after ``timeout``, and a cancel does not wait."""
    with anyio.fail_after(timeout):
        return await anyio.to_thread.run_sync(partial(resolve_public, host), abandon_on_cancel=True)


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
        deadline = None if timeout is None else anyio.current_time() + timeout
        *fallbacks, last = await aresolve_public(host, timeout=timeout)
        connect = partial(
            self._inner.connect_tcp, port=port, local_address=local_address, socket_options=socket_options
        )
        for attempts_left, address in zip(range(len(fallbacks) + 1, 1, -1), fallbacks, strict=True):
            with contextlib.suppress(*_CONNECT_ERRORS):
                return await connect(address, timeout=_share_of(deadline, attempts_left))
        return await connect(last, timeout=_share_of(deadline, 1))

    async def sleep(self, seconds: float) -> None:
        await self._inner.sleep(seconds)


def _share_of(deadline: float | None, attempts_left: int) -> float | None:
    """An even share of the time left before ``deadline`` for the next of ``attempts_left`` connection attempts."""
    if deadline is None:
        return None
    return max(deadline - anyio.current_time(), 0) / attempts_left


class _CheckedProxyTransport:
    """Sends through the proxy transport ``inner`` once the request's host is not known to be non-public.

    The proxy resolves the name itself, so a name the local resolver cannot answer is left to it.
    """

    def __init__(self, inner: Any) -> None:
        self._inner = inner

    async def handle_async_request(self, request: Any) -> Any:
        timeout = request.extensions.get("timeout", {}).get("connect")
        with contextlib.suppress(socket.gaierror):
            await aresolve_public(request.url.raw_host.decode("ascii"), timeout=timeout)
        return await self._inner.handle_async_request(request)

    async def aclose(self) -> None:
        await self._inner.aclose()

    async def __aenter__(self) -> _CheckedProxyTransport:
        await self._inner.__aenter__()
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        await self._inner.__aexit__(*exc_info)


def public_only_transport[T: (httpx.AsyncHTTPTransport, httpx2.AsyncHTTPTransport)](transport_cls: type[T]) -> T:
    """A direct ``transport_cls()`` whose every connection goes to a vetted public address."""
    transport = transport_cls()
    pool: Any = transport._pool
    pool._network_backend = _PublicOnlyBackend(pool._network_backend)
    return transport


def public_only_client_options[T: (httpx.AsyncHTTPTransport, httpx2.AsyncHTTPTransport)](
    transport_cls: type[T], *, proxy: str | None = None
) -> dict[str, Any]:
    """``transport`` and ``mounts`` for an ``AsyncClient`` of ``transport_cls``'s stack that reaches public hosts only.

    With ``proxy`` every request goes through it. Without, the environment's proxy routes are kept, as httpx would
    apply them, and every request they leave direct is pinned with :func:`public_only_transport`.
    """
    if proxy:
        return {"transport": _CheckedProxyTransport(transport_cls(proxy=proxy))}
    utils: Any = httpx2._utils if issubclass(transport_cls, httpx2.AsyncHTTPTransport) else httpx._utils
    mounts = {
        pattern: None if url is None else _CheckedProxyTransport(transport_cls(proxy=url))
        for pattern, url in utils.get_environment_proxies().items()
    }
    return {"transport": public_only_transport(transport_cls), "mounts": mounts}
