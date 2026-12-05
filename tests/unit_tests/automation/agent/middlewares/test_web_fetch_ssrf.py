import gzip
import os
import tracemalloc
import zlib

import pytest
from pytest_httpx import IteratorStream

from automation.agent.middlewares import web_fetch as web_fetch_module

BLOCKED = "Requests to private/local addresses are blocked"
PUBLIC = "93.184.216.34"
PROXY = "http://proxy.internal:3128"


async def _fetch(url: str, *, proxy_url: str | None = None):
    return await web_fetch_module._fetch_url_text(url, timeout_seconds=1, proxy_url=proxy_url)


@pytest.mark.parametrize(
    "url",
    [
        "https://localhost/admin",
        "https://127.0.0.1/config",
        "https://127.1/",
        "https://2130706433/",
        "https://0x7f000001/",
        "https://[::ffff:127.0.0.1]/",
        "https://[::1]/admin",
        "http://169.254.169.254/latest/meta-data/",
        "https://10.0.0.1/internal",
    ],
)
async def test_fetch_url_text_refuses_internal_address_spellings(url):
    with pytest.raises(ValueError, match=BLOCKED):
        await _fetch(url)


@pytest.mark.parametrize(
    ("host", "address"),
    [
        ("db", "172.18.0.2"),
        ("redis", "172.18.0.3"),
        ("sandbox", "172.18.0.4"),
        ("metadata.google.internal", "169.254.169.254"),
        ("service.local", "192.168.1.20"),
    ],
)
async def test_fetch_url_text_refuses_names_that_resolve_internally(fake_dns, fake_network, host, address):
    fake_dns.add(host, address)

    with pytest.raises(ValueError, match=BLOCKED):
        await _fetch(f"https://{host}/")

    assert fake_network.connections == []


async def test_same_host_redirect_after_dns_rebinding_is_refused(fake_dns, fake_network):
    fake_dns.add("rebind.test", PUBLIC, "169.254.169.254")
    fake_network.respond(302, headers={"Location": "/latest/meta-data/"})

    with pytest.raises(ValueError, match=BLOCKED):
        await _fetch("https://rebind.test/")

    assert [connection.host for connection in fake_network.connections] == [PUBLIC]


async def test_cross_host_redirect_to_an_internal_name_is_refused_on_the_follow_up(fake_dns, fake_network):
    fake_dns.add("public.test", PUBLIC)
    fake_dns.add("internal.test", "10.0.0.5")
    fake_network.respond(302, headers={"Location": "https://internal.test/"})

    first = await web_fetch_module.web_fetch_tool.ainvoke({"url": "https://public.test/", "prompt": ""})
    second = await web_fetch_module.web_fetch_tool.ainvoke({"url": "https://internal.test/", "prompt": ""})

    assert first == "<redirect_url>https://internal.test/</redirect_url>"
    assert BLOCKED in second
    assert [connection.host for connection in fake_network.connections] == [PUBLIC]


async def test_same_host_http_redirect_is_upgraded_to_https(httpx_mock):
    httpx_mock.add_response(url="https://site.test/", status_code=301, headers={"location": "http://site.test/new"})
    httpx_mock.add_response(url="https://site.test/new", text="ok")

    final_url, _content_type, body = await _fetch("https://site.test/")

    assert (final_url, body) == ("https://site.test/new", "ok")


async def test_same_host_redirect_to_plain_http_is_reported_instead_of_looping(httpx_mock):
    httpx_mock.add_response(
        url="https://legacy.test/doc", status_code=301, headers={"location": "http://legacy.test/doc"}
    )

    with pytest.raises(ValueError, match="redirects to plain HTTP"):
        await _fetch("https://legacy.test/doc")

    assert len(httpx_mock.get_requests()) == 1


@pytest.mark.parametrize("host", ["admin.localhost", "printer.local", "metadata.google.internal"])
async def test_proxied_fetch_refuses_a_name_reserved_for_local_use(fake_dns, httpx_mock, host):
    with pytest.raises(ValueError, match=BLOCKED):
        await _fetch(f"http://{host}:8080/", proxy_url=PROXY)

    assert httpx_mock.get_requests() == []


async def test_environment_proxy_carries_a_direct_fetch(monkeypatch, fake_dns, fake_network):
    monkeypatch.setenv("HTTP_PROXY", "http://egress.test:3128")
    fake_dns.add("public.test", PUBLIC)

    _final_url, _content_type, body = await _fetch("http://public.test/")

    assert body == "ok"
    assert [connection.host for connection in fake_network.connections] == ["egress.test"]


async def test_environment_proxy_does_not_carry_an_internal_target(monkeypatch, fake_dns, fake_network):
    monkeypatch.setenv("HTTP_PROXY", "http://egress.test:3128")
    fake_dns.add("internal.test", "10.0.0.5")

    with pytest.raises(ValueError, match=BLOCKED):
        await _fetch("http://internal.test/")

    assert fake_network.connections == []


async def test_proxied_fetch_checks_the_target_before_sending(fake_dns, httpx_mock):
    fake_dns.add("internal.test", "10.0.0.5")

    with pytest.raises(ValueError, match=BLOCKED):
        await _fetch("https://internal.test/", proxy_url=PROXY)

    assert httpx_mock.get_requests() == []


async def test_proxied_fetch_refuses_a_loopback_literal_with_a_trailing_dot(httpx_mock):
    with pytest.raises(ValueError, match=BLOCKED):
        await _fetch("https://127.0.0.1./", proxy_url=PROXY)

    assert httpx_mock.get_requests() == []


async def test_proxied_fetch_reaches_a_public_target(fake_dns, httpx_mock):
    fake_dns.add("public.test", PUBLIC)
    httpx_mock.add_response(url="https://public.test/", text="ok")

    _final_url, _content_type, body = await _fetch("https://public.test/", proxy_url=PROXY)

    assert body == "ok"
    assert fake_dns.lookups == ["public.test"]


async def test_proxied_fetch_leaves_a_name_only_the_proxy_can_resolve_to_the_proxy(fake_dns, httpx_mock):
    fake_dns.unresolvable("public.test")
    httpx_mock.add_response(url="https://public.test/", text="ok")

    _final_url, _content_type, body = await _fetch("https://public.test/", proxy_url=PROXY)

    assert body == "ok"


async def test_response_declared_over_the_size_cap_is_refused(httpx_mock, monkeypatch):
    monkeypatch.setattr(web_fetch_module, "_MAX_RESPONSE_BYTES", 1024)
    httpx_mock.add_response(url="https://site.test/", content=b"x" * 1025)

    with pytest.raises(ValueError, match="larger than 1024 bytes"):
        await _fetch("https://site.test/")


async def test_streamed_response_stops_reading_at_the_size_cap(httpx_mock, monkeypatch):
    monkeypatch.setattr(web_fetch_module, "_MAX_RESPONSE_BYTES", 1024)
    produced = []

    def chunks():
        for _ in range(100):
            produced.append(1)
            yield b"x" * 512

    httpx_mock.add_response(url="https://site.test/", stream=IteratorStream(chunks()))

    with pytest.raises(ValueError, match="larger than 1024 bytes"):
        await _fetch("https://site.test/")

    assert len(produced) < 100


async def test_response_within_the_size_cap_is_decoded_with_its_charset(httpx_mock, monkeypatch):
    monkeypatch.setattr(web_fetch_module, "_MAX_RESPONSE_BYTES", 1024)
    httpx_mock.add_response(
        url="https://site.test/",
        content="café".encode("latin-1"),
        headers={"content-type": "text/plain; charset=latin-1"},
    )

    _final_url, _content_type, body = await _fetch("https://site.test/")

    assert body == "café"


async def test_requests_only_encodings_it_can_decode_within_the_cap(fake_dns, fake_network):
    fake_dns.add("site.test", PUBLIC)

    await _fetch("https://site.test/")

    assert fake_network.connections[0].header("accept-encoding") == "gzip, deflate"


async def test_gzip_response_is_decoded(fake_dns, fake_network):
    fake_dns.add("site.test", PUBLIC)
    fake_network.respond(headers={"Content-Encoding": "gzip"}, body=gzip.compress(b"hello"))

    _final_url, _content_type, body = await _fetch("https://site.test/")

    assert body == "hello"


@pytest.mark.parametrize("wbits", [zlib.MAX_WBITS, -zlib.MAX_WBITS], ids=["zlib-wrapped", "raw"])
async def test_deflate_response_is_decoded(fake_dns, fake_network, wbits):
    compressor = zlib.compressobj(wbits=wbits)
    fake_dns.add("site.test", PUBLIC)
    fake_network.respond(
        headers={"Content-Encoding": "deflate"}, body=compressor.compress(b"hello") + compressor.flush()
    )

    _final_url, _content_type, body = await _fetch("https://site.test/")

    assert body == "hello"


async def test_compressed_response_stops_expanding_at_the_size_cap(fake_dns, fake_network, monkeypatch):
    monkeypatch.setattr(web_fetch_module, "_MAX_RESPONSE_BYTES", 1024)
    fake_dns.add("site.test", PUBLIC)
    fake_network.respond(headers={"Content-Encoding": "gzip"}, body=gzip.compress(bytes(32 * 1024 * 1024)))

    tracemalloc.start()
    try:
        with pytest.raises(ValueError, match="larger than 1024 bytes"):
            await _fetch("https://site.test/")
        _current, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    assert peak < 4 * 1024 * 1024


async def test_response_in_an_encoding_it_cannot_bound_is_refused(fake_dns, fake_network):
    fake_dns.add("site.test", PUBLIC)
    fake_network.respond(headers={"Content-Encoding": "zstd"}, body=os.urandom(64))

    with pytest.raises(ValueError, match="unsupported content encoding: zstd"):
        await _fetch("https://site.test/")


@pytest.mark.parametrize(
    "url",
    [
        "http://localhost:8000/",
        "https://127.0.0.1:5000/admin",
        "http://10.0.0.1:9000/internal",
        "https://192.168.1.1:3000/config",
        "http://169.254.169.254/",
        "https://[::1]:8080/",
    ],
)
async def test_web_fetch_tool_rejects_ssrf_urls(url):
    result = await web_fetch_module.web_fetch_tool.ainvoke({"url": url, "prompt": ""})
    assert BLOCKED in result
