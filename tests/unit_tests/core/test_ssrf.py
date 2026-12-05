import socket
import threading
import time
from ipaddress import ip_address

import anyio
import httpx
import httpx2
import pytest

from core.ssrf import (
    BlockedAddressError,
    aresolve_public,
    is_public_ip,
    public_only_client_options,
    public_only_transport,
    resolve_public,
)

PUBLIC = "93.184.216.34"
PUBLIC_V6 = "2606:2800:220:1:248:1893:25c8:1946"
PROXY = "http://proxy.test:3128"
STACKS = [
    pytest.param(httpx.AsyncClient, httpx.AsyncHTTPTransport, id="httpx"),
    pytest.param(httpx2.AsyncClient, httpx2.AsyncHTTPTransport, id="httpx2"),
]


@pytest.fixture
def hung_dns(monkeypatch):
    release = threading.Event()

    def getaddrinfo(*args, **kwargs):
        release.wait(5)
        raise socket.gaierror(socket.EAI_AGAIN, "Temporary failure in name resolution")

    monkeypatch.setattr(socket, "getaddrinfo", getaddrinfo)
    yield
    release.set()


@pytest.mark.parametrize("address", ["8.8.8.8", PUBLIC, PUBLIC_V6, "64:ff9b::808:808"])
def test_public_addresses_are_allowed(address):
    assert is_public_ip(ip_address(address))


@pytest.mark.parametrize(
    "address",
    [
        pytest.param("10.0.0.1", id="private-10"),
        pytest.param("172.16.0.1", id="private-172"),
        pytest.param("192.168.1.1", id="private-192"),
        pytest.param("127.0.0.1", id="loopback"),
        pytest.param("169.254.169.254", id="link-local-metadata"),
        pytest.param("100.64.0.1", id="shared-cgnat"),
        pytest.param("0.0.0.0", id="unspecified"),  # noqa: S104
        pytest.param("240.0.0.1", id="reserved"),
        pytest.param("255.255.255.255", id="broadcast"),
        pytest.param("224.0.0.1", id="multicast"),
        pytest.param("::1", id="v6-loopback"),
        pytest.param("::", id="v6-unspecified"),
        pytest.param("fe80::1", id="v6-link-local"),
        pytest.param("fc00::1", id="v6-unique-local"),
        pytest.param("fec0::1", id="v6-site-local"),
        pytest.param("ff0e::1", id="v6-multicast"),
        pytest.param("2001:db8::1", id="v6-documentation"),
        pytest.param("::ffff:127.0.0.1", id="v4-mapped-loopback"),
        pytest.param("::ffff:169.254.169.254", id="v4-mapped-metadata"),
        pytest.param("64:ff9b::a9fe:a9fe", id="nat64-metadata"),
        pytest.param("2002:7f00:1::", id="6to4-loopback"),
    ],
)
def test_non_public_addresses_are_refused(address):
    assert not is_public_ip(ip_address(address))


@pytest.mark.parametrize(
    "host",
    [
        "localhost",
        "127.1",
        "2130706433",
        "0x7f000001",
        "0177.0.0.1",
        "::ffff:127.0.0.1",
        "::1",
        "169.254.169.254",
        "127.0.0.1.",
    ],
)
def test_resolve_public_refuses_loopback_and_metadata_spellings(host):
    with pytest.raises(BlockedAddressError):
        resolve_public(host)


@pytest.mark.parametrize(
    ("host", "address"),
    [("db", "172.18.0.2"), ("redis", "172.18.0.3"), ("sandbox", "172.18.0.4"), ("intranet.corp.example", "10.1.2.3")],
)
def test_resolve_public_refuses_names_that_resolve_to_internal_addresses(fake_dns, host, address):
    fake_dns.add(host, address)

    with pytest.raises(BlockedAddressError) as refused:
        resolve_public(host)

    assert refused.value.address == ip_address(address)


@pytest.mark.parametrize(
    "host",
    [
        "printer.local",
        "admin.localhost",
        "ADMIN.LOCALHOST.",
        "localhost.localdomain",
        "metadata.google.internal",
        "router.home.arpa",
    ],
)
def test_resolve_public_refuses_names_reserved_for_local_use_without_looking_them_up(fake_dns, host):
    with pytest.raises(BlockedAddressError):
        resolve_public(host)

    assert fake_dns.lookups == []


def test_refusal_message_names_the_host_but_not_the_address(fake_dns):
    fake_dns.add("db.corp.example", "10.20.30.40")

    with pytest.raises(BlockedAddressError) as refused:
        resolve_public("db.corp.example")

    assert "db.corp.example" in str(refused.value)
    assert "10.20.30.40" not in str(refused.value)


@pytest.mark.parametrize("host", ["a..b", "x" * 64 + ".com"])
def test_resolve_public_reports_an_unencodable_host_as_unresolvable(host):
    with pytest.raises(socket.gaierror):
        resolve_public(host)


def test_resolve_public_refuses_when_any_answer_is_internal(fake_dns):
    fake_dns.add("mixed.test", [PUBLIC, "10.0.0.5"])

    with pytest.raises(BlockedAddressError):
        resolve_public("mixed.test")


def test_resolve_public_returns_the_vetted_addresses(fake_dns):
    fake_dns.add("public.test", [PUBLIC, PUBLIC_V6, PUBLIC])

    assert resolve_public("public.test") == [PUBLIC, PUBLIC_V6]


@pytest.mark.parametrize("transport_cls", [httpx.AsyncHTTPTransport, httpx2.AsyncHTTPTransport])
async def test_connects_to_the_vetted_address_under_the_requested_name(fake_dns, fake_network, transport_cls):
    client_cls = httpx.AsyncClient if transport_cls is httpx.AsyncHTTPTransport else httpx2.AsyncClient
    fake_dns.add("public.test", PUBLIC)

    async with client_cls(transport=public_only_transport(transport_cls)) as client:
        response = await client.get("https://public.test/page")

    assert response.status_code == 200
    [connection] = fake_network.connections
    assert (connection.host, connection.port) == (PUBLIC, 443)
    assert connection.server_hostname == "public.test"
    assert connection.header("host") == "public.test"


async def test_a_second_dns_answer_cannot_swap_the_vetted_address(fake_dns, fake_network):
    fake_dns.add("rebind.test", PUBLIC, "169.254.169.254")

    async with httpx.AsyncClient(transport=public_only_transport(httpx.AsyncHTTPTransport)) as client:
        await client.get("https://rebind.test/")

    assert [connection.host for connection in fake_network.connections] == [PUBLIC]
    assert fake_dns.lookups == ["rebind.test"]


async def test_refuses_a_name_that_resolves_internally_without_connecting(fake_dns, fake_network):
    fake_dns.add("internal.test", "10.0.0.5")

    async with httpx.AsyncClient(transport=public_only_transport(httpx.AsyncHTTPTransport)) as client:
        with pytest.raises(BlockedAddressError):
            await client.get("https://internal.test/")

    assert fake_network.connections == []


async def test_every_redirect_hop_is_vetted(fake_dns, fake_network):
    fake_dns.add("public.test", PUBLIC)
    fake_dns.add("internal.test", "169.254.169.254")
    fake_network.respond(302, headers={"Location": "http://internal.test/latest/meta-data/"})

    async with httpx.AsyncClient(
        transport=public_only_transport(httpx.AsyncHTTPTransport), follow_redirects=True
    ) as client:
        with pytest.raises(BlockedAddressError):
            await client.get("https://public.test/")

    assert [connection.host for connection in fake_network.connections] == [PUBLIC]


async def test_falls_back_to_the_next_vetted_address(fake_dns, fake_network):
    fake_dns.add("dual.test", [PUBLIC_V6, PUBLIC])
    fake_network.refuse(PUBLIC_V6)

    async with httpx.AsyncClient(transport=public_only_transport(httpx.AsyncHTTPTransport)) as client:
        response = await client.get("https://dual.test/")

    assert response.status_code == 200
    assert [connection.host for connection in fake_network.connections] == [PUBLIC]


async def test_unreachable_addresses_share_one_connect_timeout(fake_dns, fake_network):
    addresses = [PUBLIC, PUBLIC_V6, "8.8.8.8"]
    fake_dns.add("multi.test", addresses)
    for address in addresses:
        fake_network.black_hole(address)
    started = time.monotonic()

    async with httpx.AsyncClient(transport=public_only_transport(httpx.AsyncHTTPTransport)) as client:
        with pytest.raises(TimeoutError):
            await client.get("https://multi.test/", timeout=0.6)

    assert time.monotonic() - started < 1.2


async def test_a_hanging_address_leaves_time_for_the_next_one(fake_dns, fake_network):
    fake_dns.add("dual.test", [PUBLIC_V6, PUBLIC])
    fake_network.black_hole(PUBLIC_V6)
    started = time.monotonic()

    async with httpx.AsyncClient(transport=public_only_transport(httpx.AsyncHTTPTransport)) as client:
        response = await client.get("https://dual.test/", timeout=1)

    assert response.status_code == 200
    assert [connection.host for connection in fake_network.connections] == [PUBLIC]
    assert time.monotonic() - started < 0.9


@pytest.mark.parametrize("proxy", [None, PROXY])
async def test_a_hung_dns_lookup_is_bounded_by_the_connect_timeout(hung_dns, fake_network, proxy):
    started = time.monotonic()

    async with httpx.AsyncClient(**public_only_client_options(httpx.AsyncHTTPTransport, proxy=proxy)) as client:
        with pytest.raises(TimeoutError):
            await client.get("http://slow.test/", timeout=0.2)

    assert time.monotonic() - started < 2
    assert fake_network.connections == []


async def test_a_hung_dns_lookup_does_not_hold_up_cancellation(hung_dns):
    started = time.monotonic()

    with anyio.move_on_after(0.2):
        await aresolve_public("slow.test")

    assert time.monotonic() - started < 2


@pytest.mark.parametrize(("client_cls", "transport_cls"), STACKS)
async def test_an_environment_proxy_still_carries_a_public_target(
    monkeypatch, fake_dns, fake_network, client_cls, transport_cls
):
    monkeypatch.setenv("HTTP_PROXY", PROXY)
    fake_dns.add("public.test", PUBLIC)

    async with client_cls(**public_only_client_options(transport_cls)) as client:
        response = await client.get("http://public.test/page")

    assert response.status_code == 200
    [connection] = fake_network.connections
    assert (connection.host, connection.port) == ("proxy.test", 3128)
    assert bytes(connection.sent).startswith(b"GET http://public.test/page ")


@pytest.mark.parametrize(("client_cls", "transport_cls"), STACKS)
async def test_an_environment_proxy_does_not_carry_an_internal_target(
    monkeypatch, fake_dns, fake_network, client_cls, transport_cls
):
    monkeypatch.setenv("HTTP_PROXY", PROXY)
    fake_dns.add("internal.test", "10.0.0.5")

    async with client_cls(**public_only_client_options(transport_cls)) as client:
        with pytest.raises(BlockedAddressError):
            await client.get("http://internal.test/")

    assert fake_network.connections == []


@pytest.mark.parametrize(("client_cls", "transport_cls"), STACKS)
async def test_a_host_the_environment_exempts_from_the_proxy_is_still_pinned(
    monkeypatch, fake_dns, fake_network, client_cls, transport_cls
):
    monkeypatch.setenv("HTTP_PROXY", PROXY)
    monkeypatch.setenv("NO_PROXY", "internal.test,public.test")
    fake_dns.add("internal.test", "10.0.0.5")
    fake_dns.add("public.test", PUBLIC)

    async with client_cls(**public_only_client_options(transport_cls)) as client:
        with pytest.raises(BlockedAddressError):
            await client.get("http://internal.test/")
        await client.get("http://public.test/")

    assert [connection.host for connection in fake_network.connections] == [PUBLIC]
