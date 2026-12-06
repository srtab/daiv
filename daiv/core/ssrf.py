"""Outbound requests to URLs a user or the agent chose: refuse addresses that are not public.

Reading the host text is not enough. A name can resolve to an internal address, numeric spellings such as
``127.1`` or ``2130706433`` parse to one, and a later DNS answer can differ from the one that was checked.
:class:`PublicOnlyRouting` resolves the host when each connection opens, refuses it when it does not resolve or any
answer is not public, and connects to a vetted address. The URL keeps the name, so the ``Host`` header, TLS SNI and
certificate checks are unchanged, and every new connection is checked again, redirect hops included. Names reserved
for local use (``localhost``, ``.local``, ``.internal``, ``home.arpa``, ...) are refused without a lookup.

A proxy resolves names itself, so a proxied request can only be checked before it is sent, and a name the worker
cannot resolve is refused rather than left to the proxy; stopping DNS rebinding is then the proxy's job.
:meth:`PublicOnlyRouting.client_options` keeps the ``HTTP(S)_PROXY``, ``ALL_PROXY`` and ``NO_PROXY`` routes httpx
would take from the environment, checking each proxied request and pinning every direct one.
"""

from __future__ import annotations

import logging
import socket
from functools import cache, partial
from ipaddress import IPv4Address, IPv6Address, ip_address, ip_network
from typing import TYPE_CHECKING, Any

import anyio
import anyio.to_thread

if TYPE_CHECKING:
    import httpx
    import httpx2

logger = logging.getLogger("daiv.core")

_NAT64 = ip_network("64:ff9b::/96")
_LOCAL_USE_SUFFIXES = ("localhost", "local", "localdomain", "internal", "home.arpa")


class BlockedAddressError(OSError):
    """``host`` is a local-use name, does not resolve, or is or resolves to an address that is not public."""

    def __init__(self, host: str) -> None:
        self.host = host
        # One message for every reason: telling them apart would map internal DNS for the members who see it.
        super().__init__(f"{host} is blocked: it must resolve to public addresses only")


class PublicResolver:
    """Resolves a host to its addresses only when every one of them is public."""

    @staticmethod
    def is_public(ip: IPv4Address | IPv6Address) -> bool:
        """Whether ``ip`` is globally routable unicast; an IPv4 address embedded in IPv6 is judged as itself.

        ``ipaddress`` already judges an IPv4-mapped address by its IPv4 address, but calls all of NAT64 reserved.
        """
        if isinstance(ip, IPv6Address) and ip in _NAT64:
            ip = IPv4Address(int(ip) & 0xFFFFFFFF)
        if isinstance(ip, IPv6Address) and ip.is_site_local:
            return False
        return ip.is_global and not (ip.is_multicast or ip.is_reserved)

    @classmethod
    def resolve(cls, host: str) -> list[str]:
        """The addresses ``host`` resolves to, in the resolver's order, once every one of them is public.

        Raises :class:`BlockedAddressError` when any is not, or when ``host`` does not resolve.
        """
        name = host.rstrip(".").lower()
        if any(name == suffix or name.endswith(f".{suffix}") for suffix in _LOCAL_USE_SUFFIXES):
            raise BlockedAddressError(host)
        try:
            addresses = [ip_address(host.rstrip("."))]
        except ValueError:
            try:
                infos = socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)
            except (socket.gaierror, UnicodeError) as exc:
                raise BlockedAddressError(host) from exc
            addresses = [ip_address(info[4][0]) for info in infos]
        for address in addresses:
            if not cls.is_public(address):
                raise BlockedAddressError(host)
        return list(dict.fromkeys(str(address) for address in addresses))

    @classmethod
    async def aresolve(cls, host: str, *, timeout: float | None = None) -> list[str]:
        """:meth:`resolve` in a worker thread; ``TimeoutError`` after ``timeout``, and a cancel does not wait."""
        with anyio.fail_after(timeout):
            return await anyio.to_thread.run_sync(partial(cls.resolve, host), abandon_on_cancel=True)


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
        *fallbacks, last = await PublicResolver.aresolve(host, timeout=timeout)
        connect = partial(
            self._inner.connect_tcp, port=port, local_address=local_address, socket_options=socket_options
        )
        for index, address in enumerate(fallbacks):
            try:
                return await connect(address, timeout=self._share_of(deadline, len(fallbacks) + 1 - index))
            except self._connect_errors() as exc:
                # Safe to go on: another vetted address remains, and the last address's error is the one raised.
                logger.debug("Connecting to %s at %s failed, trying its next address: %r", host, address, exc)
        return await connect(last, timeout=self._share_of(deadline, 1))

    async def sleep(self, seconds: float) -> None:
        await self._inner.sleep(seconds)

    @staticmethod
    @cache
    def _connect_errors() -> tuple[type[Exception], ...]:
        import httpcore
        import httpcore2

        return (
            OSError,
            httpcore.ConnectError,
            httpcore.ConnectTimeout,
            httpcore2.ConnectError,
            httpcore2.ConnectTimeout,
        )

    @staticmethod
    def _share_of(deadline: float | None, attempts_left: int) -> float | None:
        """An even share of the time left before ``deadline`` for the next of ``attempts_left`` connection attempts."""
        if deadline is None:
            return None
        return max(deadline - anyio.current_time(), 0) / attempts_left


class _CheckedProxyTransport:
    """Sends through the proxy transport ``inner`` once the request's host resolves to public addresses only."""

    def __init__(self, inner: Any) -> None:
        self._inner = inner

    async def handle_async_request(self, request: Any) -> Any:
        timeout = request.extensions.get("timeout", {}).get("connect")
        await PublicResolver.aresolve(request.url.raw_host.decode("ascii"), timeout=timeout)
        return await self._inner.handle_async_request(request)

    async def aclose(self) -> None:
        await self._inner.aclose()

    async def __aenter__(self) -> _CheckedProxyTransport:
        await self._inner.__aenter__()
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        await self._inner.__aexit__(*exc_info)


class PublicOnlyRouting[T: (httpx.AsyncHTTPTransport, httpx2.AsyncHTTPTransport)]:
    """Transports of one HTTP stack, httpx or httpx2, that reach public hosts only."""

    def __init__(self, transport_cls: type[T]) -> None:
        self._transport_cls = transport_cls

    def transport(self) -> T:
        """A direct transport whose every connection goes to a vetted public address."""
        transport = self._transport_cls()
        pool: Any = transport._pool
        pool._network_backend = _PublicOnlyBackend(pool._network_backend)
        return transport

    def client_options(self, *, proxy: str | None = None) -> dict[str, Any]:
        """``transport`` and ``mounts`` for an ``AsyncClient`` of this stack that reaches public hosts only.

        With ``proxy`` every request goes through it. Without, the environment's proxy routes are kept, as httpx
        would apply them, and every request they leave direct is pinned with :meth:`transport`.
        """
        import httpx._utils
        import httpx2._utils

        if proxy:
            return {"transport": _CheckedProxyTransport(self._transport_cls(proxy=proxy))}
        utils: Any = httpx2._utils if issubclass(self._transport_cls, httpx2.AsyncHTTPTransport) else httpx._utils
        mounts = {
            pattern: None if url is None else _CheckedProxyTransport(self._transport_cls(proxy=url))
            for pattern, url in utils.get_environment_proxies().items()
        }
        return {"transport": self.transport(), "mounts": mounts}
