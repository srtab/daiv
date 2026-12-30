from __future__ import annotations

import gzip
import hashlib
import os
import re
import tracemalloc
import zlib
from unittest.mock import Mock, patch

from django.core.cache import cache

import httpx
import openai
import pytest
from langchain_core.language_models.fake_chat_models import FakeMessagesListChatModel
from langchain_core.messages import AIMessage
from pydantic import SecretStr
from pytest_httpx import IteratorStream

from automation.agent.middlewares import web_fetch as web_fetch_module


def _fake_model(content: str | list) -> FakeMessagesListChatModel:
    return FakeMessagesListChatModel(responses=[AIMessage(content=content)])


@pytest.fixture(autouse=True)
def _clear_cache():
    cache.clear()


async def test_upgrade_http_to_https():
    assert web_fetch_module._upgrade_http_to_https("http://example.com") == "https://example.com"
    assert web_fetch_module._upgrade_http_to_https("https://example.com") == "https://example.com"
    assert (
        web_fetch_module._upgrade_http_to_https("https://example.com/path?query=value")
        == "https://example.com/path?query=value"
    )
    assert (
        web_fetch_module._upgrade_http_to_https("https://example.com/path?query=value#fragment")
        == "https://example.com/path?query=value#fragment"
    )


async def test_is_valid_http_url():
    assert web_fetch_module._is_valid_http_url("http://example.com")
    assert web_fetch_module._is_valid_http_url("https://example.com")
    assert web_fetch_module._is_valid_http_url("https://example.com/path?query=value")
    assert web_fetch_module._is_valid_http_url("https://example.com/path?query=value#fragment")
    assert not web_fetch_module._is_valid_http_url("not-a-url")
    assert not web_fetch_module._is_valid_http_url("file:///local/path")
    assert not web_fetch_module._is_valid_http_url("ftp://example.com")


async def test_fetch_url_text(httpx_mock):
    httpx_mock.add_response(
        url="https://example.com",
        status_code=200,
        headers={"content-type": "text/html"},
        text="<html><body>Hello, world!</body></html>",
    )
    result = await web_fetch_module._PageFetcher(timeout_seconds=1, proxy_url=None).fetch("https://example.com")
    assert result == ("https://example.com", "text/html", "<html><body>Hello, world!</body></html>")


async def test_fetch_url_text_cross_host_redirect_returns_special_tag(httpx_mock):
    httpx_mock.add_response(url="https://site.test", status_code=302, headers={"location": "https://other.test/path"})
    with (
        patch.object(web_fetch_module, "site_settings") as mock_site_settings,
        patch.object(web_fetch_module, "automation_env_settings") as mock_env_settings,
    ):
        mock_site_settings.web_fetch_timeout_seconds = 1
        mock_env_settings.WEB_FETCH_PROXY_URL = None

        result = await web_fetch_module.web_fetch_tool.ainvoke({"url": "https://site.test", "prompt": "x"})
    assert result == "<redirect_url>https://other.test/path</redirect_url>"


async def test_cross_host_redirect_keeps_the_requested_fragment(httpx_mock):
    httpx_mock.add_response(url="https://site.test/a", status_code=302, headers={"location": "https://other.test/b"})
    with (
        patch.object(web_fetch_module, "site_settings") as mock_site_settings,
        patch.object(web_fetch_module, "automation_env_settings") as mock_env_settings,
    ):
        mock_site_settings.web_fetch_timeout_seconds = 1
        mock_env_settings.WEB_FETCH_PROXY_URL = None

        result = await web_fetch_module.web_fetch_tool.ainvoke({"url": "https://site.test/a#breaking", "prompt": "x"})
    assert result == "<redirect_url>https://other.test/b#breaking</redirect_url>"


async def test_fetch_url_text_same_host_redirect_is_followed(httpx_mock):
    httpx_mock.add_response(url="https://site.test", status_code=302, headers={"location": "/new-path"})
    httpx_mock.add_response(
        url="https://site.test/new-path",
        status_code=200,
        headers={"content-type": "text/html"},
        text="<html><body>Redirected</body></html>",
    )
    with (
        patch.object(web_fetch_module, "site_settings") as mock_site_settings,
        patch.object(web_fetch_module, "automation_env_settings") as mock_env_settings,
    ):
        mock_site_settings.web_fetch_timeout_seconds = 1
        mock_env_settings.WEB_FETCH_PROXY_URL = None
        mock_site_settings.web_fetch_max_content_chars = 999_999
        result = await web_fetch_module.web_fetch_tool.ainvoke({"url": "https://site.test", "prompt": ""})
    assert result == "Contents of https://site.test:\nRedirected"


async def test_fetch_url_text_same_host_redirect_depth_limit(httpx_mock):
    for i in range(web_fetch_module._MAX_REDIRECTS + 1):
        httpx_mock.add_response(url=f"https://site.test/{i}", status_code=302, headers={"location": f"/{i + 1}"})

    with pytest.raises(ValueError, match="Too many redirects"):
        await web_fetch_module._PageFetcher(timeout_seconds=1, proxy_url=None).fetch("https://site.test/0")


async def test_cache_key_for_response():
    assert (
        web_fetch_module._cache_key_for_response(url="https://example.com", prompt="x")
        == f"web_fetch:response:{hashlib.sha256(b'https://example.com\nx').hexdigest()}"
    )


async def test_cache_keys_change_with_the_allowed_internal_networks(allow_internal_networks):
    def keys():
        return (
            web_fetch_module._cache_key_for_response(url="https://wiki.corp/", prompt="x"),
            web_fetch_module._cache_key_for_page("https://wiki.corp/"),
        )

    before = keys()
    allow_internal_networks("10.0.0.0/8")
    allowed = keys()
    allow_internal_networks("192.168.0.0/16", "10.0.0.0/8")
    widened = keys()
    allow_internal_networks("10.0.0.0/8", "192.168.0.0/16")

    assert len({before, allowed, widened}) == 3
    assert keys() == widened


async def test_get_cached_response():

    cache.set(web_fetch_module._cache_key_for_response(url="https://example.com", prompt="x"), "ANSWER")
    assert web_fetch_module._get_cached_response(url="https://example.com", prompt="x") == "ANSWER"
    assert web_fetch_module._get_cached_response(url="https://example.com", prompt="y") is None


async def test_set_cached_response():

    web_fetch_module._set_cached_response(url="https://example.com", prompt="x", response="ANSWER")
    assert cache.get(web_fetch_module._cache_key_for_response(url="https://example.com", prompt="x")) == "ANSWER"


async def test_fetch_markdown_for_url(httpx_mock):
    httpx_mock.add_response(
        url="https://example.com",
        status_code=200,
        headers={"content-type": "text/html"},
        text="<html><body>Hello, world!</body></html>",
    )
    with (
        patch.object(web_fetch_module, "site_settings") as mock_site_settings,
        patch.object(web_fetch_module, "automation_env_settings") as mock_env_settings,
    ):
        mock_site_settings.web_fetch_timeout_seconds = 1
        mock_site_settings.web_fetch_max_content_chars = 999_999
        mock_env_settings.WEB_FETCH_PROXY_URL = None

        result = await web_fetch_module._fetch_markdown_for_url("https://example.com")
    assert result.content == "Hello, world!"


async def test_caches_full_response_by_url_and_prompt(httpx_mock):

    httpx_mock.add_response(
        url="https://example.com/page",
        status_code=200,
        headers={"content-type": "text/html"},
        text="<html><body><h1>Title</h1><p>Body</p></body></html>",
    )
    with (
        patch.object(web_fetch_module, "get_model") as mock_get_model,
        patch.object(web_fetch_module, "site_settings") as mock_site_settings,
        patch.object(web_fetch_module, "automation_env_settings") as mock_env_settings,
    ):
        mock_site_settings.web_fetch_cache_ttl_seconds = 15 * 60
        mock_site_settings.web_fetch_timeout_seconds = 1
        mock_env_settings.WEB_FETCH_PROXY_URL = None
        mock_site_settings.web_fetch_max_content_chars = 999_999
        mock_site_settings.web_fetch_model_name = "openrouter:openai/gpt-4.1-mini"
        mock_site_settings.web_fetch_fallback_model_name = ""

        mock_get_model.return_value = _fake_model("ANSWER")

        result1 = await web_fetch_module.web_fetch_tool.ainvoke({
            "url": "https://example.com/page",
            "prompt": "Summarize",
        })
        result2 = await web_fetch_module.web_fetch_tool.ainvoke({
            "url": "https://example.com/page",
            "prompt": "Summarize",
        })

    assert result1 == "ANSWER"
    assert result2 == "ANSWER"
    assert httpx_mock.get_requests()
    mock_get_model.assert_called_once_with(
        model="openrouter:openai/gpt-4.1-mini", timeout=web_fetch_module.WEB_FETCH_MODEL_TIMEOUT_SECONDS, max_retries=0
    )


_REASONING_BLOCK = {"type": "reasoning", "summary": [], "encrypted_content": "gAAAAopaque"}


@pytest.mark.parametrize(
    ("blocks", "expected", "cached"),
    [
        pytest.param(
            [_REASONING_BLOCK, {"type": "text", "text": "ANSWER", "phase": "final_answer"}],
            "ANSWER",
            "ANSWER",
            id="answer-text",
        ),
        pytest.param(
            [_REASONING_BLOCK],
            "No model answered your prompt. This is the whole page.\nContents of https://example.com/page:\nBody",
            None,
            id="no-answer-text",
        ),
    ],
)
async def test_summary_keeps_only_the_answer_text_of_content_blocks(httpx_mock, blocks, expected, cached):

    httpx_mock.add_response(
        url="https://example.com/page",
        status_code=200,
        headers={"content-type": "text/html"},
        text="<html><body><p>Body</p></body></html>",
    )
    with (
        patch.object(web_fetch_module, "get_model") as mock_get_model,
        patch.object(web_fetch_module, "site_settings") as mock_site_settings,
        patch.object(web_fetch_module, "automation_env_settings") as mock_env_settings,
    ):
        mock_site_settings.web_fetch_cache_ttl_seconds = 15 * 60
        mock_site_settings.web_fetch_timeout_seconds = 1
        mock_env_settings.WEB_FETCH_PROXY_URL = None
        mock_site_settings.web_fetch_max_content_chars = 999_999
        mock_site_settings.web_fetch_model_name = "openai:gpt-6-luna"
        mock_site_settings.web_fetch_fallback_model_name = ""
        mock_get_model.return_value = _fake_model(blocks)

        result = await web_fetch_module.web_fetch_tool.ainvoke({"url": "https://example.com/page", "prompt": "P"})

    assert result == expected
    assert web_fetch_module._get_cached_response(url="https://example.com/page", prompt="P") == cached


async def test_cache_key_changes_with_prompt(httpx_mock):

    httpx_mock.add_response(
        url="https://example.com/page",
        status_code=200,
        headers={"content-type": "text/html"},
        text="<html><body><h1>Title</h1><p>Body</p></body></html>",
    )
    httpx_mock.add_response(
        url="https://example.com/page",
        status_code=200,
        headers={"content-type": "text/html"},
        text="<html><body><h1>Title</h1><p>Body</p></body></html>",
    )
    with (
        patch.object(web_fetch_module, "get_model") as mock_get_model,
        patch.object(web_fetch_module, "site_settings") as mock_site_settings,
        patch.object(web_fetch_module, "automation_env_settings") as mock_env_settings,
    ):
        mock_site_settings.web_fetch_cache_ttl_seconds = 15 * 60
        mock_site_settings.web_fetch_timeout_seconds = 1
        mock_env_settings.WEB_FETCH_PROXY_URL = None
        mock_site_settings.web_fetch_max_content_chars = 999_999
        mock_site_settings.web_fetch_model_name = "openrouter:openai/gpt-4.1-mini"
        mock_site_settings.web_fetch_fallback_model_name = ""

        mock_get_model.return_value = _fake_model("ANSWER")

        await web_fetch_module.web_fetch_tool.ainvoke({"url": "https://example.com/page", "prompt": "P1"})
        await web_fetch_module.web_fetch_tool.ainvoke({"url": "https://example.com/page", "prompt": "P2"})

    assert len(httpx_mock.get_requests()) == 2


async def test_invalid_url_returns_message():
    result = await web_fetch_module.web_fetch_tool.ainvoke({"url": "not-a-url", "prompt": "x"})
    assert result == "error: Invalid URL. Provide a fully-formed http(s) URL (e.g., https://example.com)."


async def test_logs_the_outcome_of_each_call(httpx_mock, caplog):
    httpx_mock.add_response(url="https://example.com/gone", status_code=404)
    with (
        patch.object(web_fetch_module, "site_settings") as mock_site_settings,
        patch.object(web_fetch_module, "automation_env_settings") as mock_env_settings,
        caplog.at_level("INFO", logger="daiv.tools"),
    ):
        mock_site_settings.web_fetch_timeout_seconds = 1
        mock_env_settings.WEB_FETCH_PROXY_URL = None

        await web_fetch_module.web_fetch_tool.ainvoke({"url": "https://example.com/gone", "prompt": "x"})

    assert "[web_fetch] Tool result (outcome=fetch_error, chars=" in caplog.text
    assert "url=https://example.com/gone" in caplog.text


async def test_empty_prompt_returns_contents(httpx_mock):
    httpx_mock.add_response(
        url="https://example.com",
        status_code=200,
        headers={"content-type": "text/html"},
        text="<html><body>CONTENT</body></html>",
    )
    with (
        patch.object(web_fetch_module, "site_settings") as mock_site_settings,
        patch.object(web_fetch_module, "automation_env_settings") as mock_env_settings,
    ):
        mock_site_settings.web_fetch_timeout_seconds = 1
        mock_env_settings.WEB_FETCH_PROXY_URL = None
        mock_site_settings.web_fetch_max_content_chars = 999_999
        mock_site_settings.web_fetch_model_name = None

        result = await web_fetch_module.web_fetch_tool.ainvoke({"url": "https://example.com", "prompt": ""})
    assert result == "Contents of https://example.com:\nCONTENT"


SPHINX_PAGE = """<html><body>
<nav><ul><li><a href="#features">Features</a></li><li><a href="#removed">Removed</a></li></ul></nav>
<section id="s-features"><span id="features"></span>
  <h2>Features<a class="headerlink" href="#features">¶</a></h2><p>new feature body</p>
  <section id="s-minor"><span id="minor"></span>
    <h3>Minor<a class="headerlink" href="#minor">¶</a></h3><p>minor body</p>
  </section>
</section>
<section id="s-removed"><span id="removed"></span>
  <h2>Removed<a class="headerlink" href="#removed">¶</a></h2><p>removed body</p>
</section>
</body></html>"""

GITHUB_PAGE = """<html><body><article class="markdown-body">
<div class="markdown-heading"><h2 class="heading-element">1.0.2</h2>
  <a class="anchor" href="#102" id="user-content-102"><svg></svg></a></div>
<p>release two body</p>
<div class="markdown-heading"><h2 class="heading-element">1.0.1</h2>
  <a class="anchor" href="#101" id="user-content-101"><svg></svg></a></div>
<p>release one body</p>
</article></body></html>"""


@pytest.mark.parametrize(
    ("page", "fragment", "kept", "dropped"),
    [
        pytest.param(SPHINX_PAGE, "features", ["new feature body", "minor body"], ["removed body"], id="sphinx"),
        pytest.param(SPHINX_PAGE, "minor", ["minor body"], ["new feature body", "removed body"], id="sphinx-sub"),
        pytest.param(SPHINX_PAGE, "s-removed", ["removed body"], ["new feature body"], id="container-id"),
        pytest.param(GITHUB_PAGE, "102", ["release two body"], ["release one body"], id="github-self-link"),
        pytest.param(
            '<html><body><h2 id="características">C</h2><p>accent body</p><h2>Next</h2><p>next body</p></body></html>',
            "caracter%C3%ADsticas",
            ["accent body"],
            ["next body"],
            id="percent-encoded",
        ),
    ],
)
async def test_html_page_returns_only_the_named_section(page, fragment, kept, dropped):
    result = web_fetch_module._html_page(page, fragment, max_chars=999_999)

    assert result.fragment_note == ""
    for text in kept:
        assert text in result.content
    for text in dropped:
        assert text not in result.content


@pytest.mark.parametrize(
    ("page", "fragment"),
    [
        pytest.param(
            '<html><body><a href="#usage">Usage</a><h2>Usage</h2><p>body</p></body></html>',
            "usage",
            id="link-only-points-at-fragment",
        ),
        pytest.param(
            '<html><body><h2>Intro</h2><p>intro body</p><div id="comments"></div>'
            "<footer><h2>Footer</h2><p>footer links</p></footer></body></html>",
            "comments",
            id="empty-anchor-not-on-a-heading",
        ),
    ],
)
async def test_html_page_without_the_named_section_returns_the_whole_page(page, fragment):
    result = web_fetch_module._html_page(page, fragment, max_chars=999_999)

    assert result.fragment_note == f"The page has no #{fragment} section."
    assert "body" in result.content


async def test_section_anchors_prefer_the_heading_permalink_over_a_cross_reference():
    page = (
        '<html><body><h3>Changes to <a href="#queryset-api"><code>QuerySet</code></a>'
        '<a class="headerlink" href="#changes-to-queryset">¶</a></h3></body></html>'
    )

    assert web_fetch_module._html_page(page, "", max_chars=0).anchors == ["#changes-to-queryset  Changes to QuerySet"]


async def test_unmatched_fragment_says_the_whole_page_is_returned(httpx_mock):
    httpx_mock.add_response(
        url="https://docs.test/releases/", status_code=200, headers={"content-type": "text/html"}, text=SPHINX_PAGE
    )
    with (
        patch.object(web_fetch_module, "site_settings") as mock_site_settings,
        patch.object(web_fetch_module, "automation_env_settings") as mock_env_settings,
    ):
        mock_site_settings.web_fetch_timeout_seconds = 1
        mock_env_settings.WEB_FETCH_PROXY_URL = None
        mock_site_settings.web_fetch_max_content_chars = 999_999
        mock_site_settings.web_fetch_model_name = None

        result = await web_fetch_module.web_fetch_tool.ainvoke({
            "url": "https://docs.test/releases/#v2-0",
            "prompt": "",
        })

    assert result.startswith("Note: The page has no #v2-0 section. This is the whole page.\nContents of")
    assert "removed body" in result


async def test_fragment_fetches_the_page_once_and_returns_only_that_section(httpx_mock):
    httpx_mock.add_response(
        url="https://docs.test/releases/", status_code=200, headers={"content-type": "text/html"}, text=SPHINX_PAGE
    )
    with (
        patch.object(web_fetch_module, "site_settings") as mock_site_settings,
        patch.object(web_fetch_module, "automation_env_settings") as mock_env_settings,
    ):
        mock_site_settings.web_fetch_timeout_seconds = 1
        mock_env_settings.WEB_FETCH_PROXY_URL = None
        mock_site_settings.web_fetch_max_content_chars = 999_999
        mock_site_settings.web_fetch_model_name = None

        result = await web_fetch_module.web_fetch_tool.ainvoke({
            "url": "https://docs.test/releases/#removed",
            "prompt": "",
        })

    assert "removed body" in result
    assert "new feature body" not in result
    assert [str(request.url) for request in httpx_mock.get_requests()] == ["https://docs.test/releases/"]


async def test_rejects_large_content_and_lists_section_anchors(httpx_mock):
    httpx_mock.add_response(
        url="https://docs.test/releases/", status_code=200, headers={"content-type": "text/html"}, text=SPHINX_PAGE
    )
    with (
        patch.object(web_fetch_module, "site_settings") as mock_site_settings,
        patch.object(web_fetch_module, "automation_env_settings") as mock_env_settings,
    ):
        mock_site_settings.web_fetch_timeout_seconds = 1
        mock_site_settings.web_fetch_cache_ttl_seconds = 60
        mock_env_settings.WEB_FETCH_PROXY_URL = None
        mock_site_settings.web_fetch_max_content_chars = 5

        result = await web_fetch_module.web_fetch_tool.ainvoke({
            "url": "https://docs.test/releases/#missing",
            "prompt": "x",
        })

    assert result.startswith("error: Page content is too large to analyze in one pass")
    assert "#missing" in result
    assert "#features  Features\n#minor  Minor\n#removed  Removed" in result
    assert "narrower URL" not in result


@pytest.mark.parametrize(
    ("fragment", "expected"),
    [
        pytest.param(
            "features", "Fetch one of its subsections instead by adding its anchor", id="lists-its-subsections"
        ),
        pytest.param("removed", "Fetch a narrower URL instead", id="no-subsections"),
    ],
)
async def test_rejects_a_large_section_without_offering_it_again(httpx_mock, fragment, expected):
    httpx_mock.add_response(
        url="https://docs.test/releases/", status_code=200, headers={"content-type": "text/html"}, text=SPHINX_PAGE
    )
    with (
        patch.object(web_fetch_module, "site_settings") as mock_site_settings,
        patch.object(web_fetch_module, "automation_env_settings") as mock_env_settings,
    ):
        mock_site_settings.web_fetch_timeout_seconds = 1
        mock_site_settings.web_fetch_cache_ttl_seconds = 60
        mock_env_settings.WEB_FETCH_PROXY_URL = None
        mock_site_settings.web_fetch_max_content_chars = 5

        result = await web_fetch_module.web_fetch_tool.ainvoke({
            "url": f"https://docs.test/releases/#{fragment}",
            "prompt": "x",
        })

    assert result.startswith(f"error: The #{fragment} section is too large to analyze in one pass")
    assert expected in result
    assert f"#{fragment}  " not in result
    assert "#removed  Removed" not in result


async def test_section_fetches_after_a_large_page_reuse_its_body(httpx_mock):
    httpx_mock.add_response(
        url="https://docs.test/releases/", status_code=200, headers={"content-type": "text/html"}, text=SPHINX_PAGE
    )
    with (
        patch.object(web_fetch_module, "site_settings") as mock_site_settings,
        patch.object(web_fetch_module, "automation_env_settings") as mock_env_settings,
    ):
        mock_site_settings.web_fetch_timeout_seconds = 1
        mock_site_settings.web_fetch_cache_ttl_seconds = 60
        mock_env_settings.WEB_FETCH_PROXY_URL = None
        mock_site_settings.web_fetch_model_name = None
        mock_site_settings.web_fetch_max_content_chars = 40

        too_large = await web_fetch_module.web_fetch_tool.ainvoke({"url": "https://docs.test/releases/", "prompt": ""})
        section = await web_fetch_module.web_fetch_tool.ainvoke({
            "url": "https://docs.test/releases/#removed",
            "prompt": "",
        })

    assert too_large.startswith("error: Page content is too large")
    assert "removed body" in section
    assert len(httpx_mock.get_requests()) == 1


async def test_rejects_large_text_content_without_anchors(httpx_mock):
    httpx_mock.add_response(
        url="https://example.com/CHANGES.rst", status_code=200, headers={"content-type": "text/plain"}, text="X" * 10
    )
    with (
        patch.object(web_fetch_module, "site_settings") as mock_site_settings,
        patch.object(web_fetch_module, "automation_env_settings") as mock_env_settings,
    ):
        mock_site_settings.web_fetch_timeout_seconds = 1
        mock_env_settings.WEB_FETCH_PROXY_URL = None
        mock_site_settings.web_fetch_max_content_chars = 5

        result = await web_fetch_module.web_fetch_tool.ainvoke({
            "url": "https://example.com/CHANGES.rst#v5-0",
            "prompt": "x",
        })

    assert result.startswith("error: Page content is too large to analyze in one pass")
    assert "#v5-0 was ignored: only HTML pages can be narrowed to a section." in result
    assert "#fragment" not in result


async def test_get_auth_headers_exact_domain_match():
    with patch.object(web_fetch_module, "site_settings") as mock_site_settings:
        mock_site_settings.web_fetch_auth_headers = {"context7.com": {"X-API-Key": SecretStr("sk-abc")}}
        result = web_fetch_module._get_auth_headers_for_url("https://context7.com/api/v1/context")
    assert result == {"X-API-Key": "sk-abc"}


async def test_get_auth_headers_subdomain_match():
    with patch.object(web_fetch_module, "site_settings") as mock_site_settings:
        mock_site_settings.web_fetch_auth_headers = {"context7.com": {"X-API-Key": SecretStr("sk-abc")}}
        result = web_fetch_module._get_auth_headers_for_url("https://api.context7.com/endpoint")
    assert result == {}


async def test_get_auth_headers_no_match():
    with patch.object(web_fetch_module, "site_settings") as mock_site_settings:
        mock_site_settings.web_fetch_auth_headers = {"context7.com": {"X-API-Key": SecretStr("sk-abc")}}
        result = web_fetch_module._get_auth_headers_for_url("https://example.com/page")
    assert result == {}


async def test_get_auth_headers_rejects_false_suffix():
    with patch.object(web_fetch_module, "site_settings") as mock_site_settings:
        mock_site_settings.web_fetch_auth_headers = {"context7.com": {"X-API-Key": SecretStr("sk-abc")}}
        result = web_fetch_module._get_auth_headers_for_url("https://notcontext7.com/page")
    assert result == {}


async def test_get_auth_headers_more_specific_domain_wins():
    with patch.object(web_fetch_module, "site_settings") as mock_site_settings:
        mock_site_settings.web_fetch_auth_headers = {
            "example.com": {"X-API-Key": SecretStr("generic")},
            "api.example.com": {"X-API-Key": SecretStr("specific")},
        }
        result = web_fetch_module._get_auth_headers_for_url("https://api.example.com/v1")
    assert result == {"X-API-Key": "specific"}


async def test_fetch_url_text_injects_auth_headers(httpx_mock):
    httpx_mock.add_response(
        url="https://example.com/api/v1/context",
        status_code=200,
        headers={"content-type": "application/json"},
        text='{"result": "ok"}',
    )
    with (
        patch.object(web_fetch_module, "site_settings") as mock_site_settings,
        patch.object(web_fetch_module, "automation_env_settings") as mock_env_settings,
    ):
        mock_site_settings.web_fetch_auth_headers = {"example.com": {"X-API-Key": SecretStr("sk-abc")}}
        mock_site_settings.web_fetch_timeout_seconds = 1
        mock_env_settings.WEB_FETCH_PROXY_URL = None
        mock_site_settings.web_fetch_max_content_chars = 999_999
        mock_site_settings.web_fetch_model_name = None

        result = await web_fetch_module.web_fetch_tool.ainvoke({
            "url": "https://example.com/api/v1/context",
            "prompt": "",
        })

    sent_requests = httpx_mock.get_requests()
    assert len(sent_requests) == 1
    assert sent_requests[0].headers["X-API-Key"] == "sk-abc"
    assert "example.com" in result


FIRST_MODEL = "openai:first"
SECOND_MODEL = "anthropic:second"
PAGE_URL = "https://example.com/page"
_MODEL_REQUEST = httpx.Request("POST", "https://llm.internal.example/v1/chat")
SPEND_LIMIT = openai.RateLimitError(
    "You exceeded your current quota at https://llm.internal.example/v1",
    response=httpx.Response(429, request=_MODEL_REQUEST),
    body=None,
)
TIMED_OUT = openai.APITimeoutError(request=_MODEL_REQUEST)
NO_KEY = RuntimeError("Provider 'openai' has no API key configured.")


class _StubModels:
    """Stands in for ``get_model``: each model answers or raises what the test gives it, and every ask is recorded."""

    def __init__(self) -> None:
        self.answers: dict[str, str | list | Exception] = {FIRST_MODEL: "FIRST ANSWER", SECOND_MODEL: "SECOND ANSWER"}
        self.unbuildable: dict[str, Exception] = {}
        self.asked: list[tuple[str, list]] = []

    @property
    def names_asked(self) -> list[str]:
        return [name for name, _messages in self.asked]

    def get_model(self, *, model: str, timeout: int, max_retries: int) -> _StubModel:
        assert (timeout, max_retries) == (web_fetch_module.WEB_FETCH_MODEL_TIMEOUT_SECONDS, 0)
        if error := self.unbuildable.get(model):
            raise error
        return _StubModel(model, self)


class _StubModel:
    def __init__(self, name: str, models: _StubModels) -> None:
        self._name = name
        self._models = models

    async def ainvoke(self, messages: list) -> AIMessage:
        self._models.asked.append((self._name, messages))
        answer = self._models.answers[self._name]
        if isinstance(answer, Exception):
            raise answer
        return AIMessage(content=answer)


@pytest.fixture
def page_models(monkeypatch) -> _StubModels:
    """The two page models set by their variables, each answering until a test makes it fail."""
    models = _StubModels()
    monkeypatch.setenv("DAIV_WEB_FETCH_MODEL_NAME", FIRST_MODEL)
    monkeypatch.setenv("DAIV_WEB_FETCH_FALLBACK_MODEL_NAME", SECOND_MODEL)
    monkeypatch.setattr(web_fetch_module, "get_model", models.get_model)
    return models


@pytest.fixture
def serve_page(httpx_mock):
    def serve(text: str, *, content_type: str = "text/plain") -> None:
        httpx_mock.add_response(url=PAGE_URL, headers={"content-type": content_type}, text=text, is_reusable=True)

    return serve


async def _ask_about_page(prompt: str = "What is it?", *, fragment: str = "") -> str:
    return await web_fetch_module.web_fetch_tool.ainvoke({"url": f"{PAGE_URL}{fragment}", "prompt": prompt})


def _errors(caplog) -> list[str]:
    return [
        record.getMessage() for record in caplog.records if record.name == "daiv.tools" and record.levelname == "ERROR"
    ]


async def test_the_second_model_is_not_asked_when_the_first_answers(page_models, serve_page, caplog):
    serve_page("PAGE")

    assert await _ask_about_page() == "FIRST ANSWER"
    assert page_models.names_asked == [FIRST_MODEL]
    assert _errors(caplog) == []


@pytest.mark.parametrize(
    "failure",
    [
        pytest.param(SPEND_LIMIT, id="spend-limit"),
        pytest.param(TIMED_OUT, id="timeout"),
        pytest.param("", id="empty-answer"),
        pytest.param(" \n", id="blank-answer"),
        pytest.param([_REASONING_BLOCK], id="reasoning-without-text"),
    ],
)
async def test_the_second_model_answers_the_same_prompt_when_the_first_fails(page_models, serve_page, caplog, failure):
    serve_page("PAGE")
    page_models.answers[FIRST_MODEL] = failure

    assert await _ask_about_page() == "SECOND ANSWER"

    assert page_models.names_asked == [FIRST_MODEL, SECOND_MODEL]
    (_, asked_first), (_, asked_second) = page_models.asked
    assert asked_second == asked_first
    assert "PAGE" in asked_second[-1].content and "What is it?" in asked_second[-1].content
    [error] = _errors(caplog)
    assert FIRST_MODEL in error


async def test_the_second_model_answers_when_the_first_cannot_be_built(page_models, serve_page, caplog):
    serve_page("PAGE")
    page_models.unbuildable[FIRST_MODEL] = NO_KEY

    assert await _ask_about_page() == "SECOND ANSWER"

    [error] = _errors(caplog)
    assert FIRST_MODEL in error


@pytest.mark.parametrize("second", ["", FIRST_MODEL], ids=["set-empty", "same-as-the-first"])
async def test_without_a_second_model_the_first_one_s_failure_leaves_page_text(
    page_models, serve_page, monkeypatch, caplog, second
):
    monkeypatch.setenv("DAIV_WEB_FETCH_FALLBACK_MODEL_NAME", second)
    serve_page("x" * 40_000)
    page_models.answers[FIRST_MODEL] = SPEND_LIMIT

    result = await _ask_about_page()

    assert result.startswith("No model answered your prompt.")
    assert result.endswith(f"Contents of {PAGE_URL}:\n{'x' * 10_000}")
    assert page_models.names_asked == [FIRST_MODEL]
    assert len(_errors(caplog)) == 1


@pytest.mark.django_db(transaction=True)
async def test_a_bare_name_and_its_full_spec_are_the_same_model(page_models, serve_page, monkeypatch):
    monkeypatch.setenv("DAIV_WEB_FETCH_MODEL_NAME", "gpt-6-luna")
    monkeypatch.setenv("DAIV_WEB_FETCH_FALLBACK_MODEL_NAME", "openai:gpt-6-luna")
    serve_page("PAGE")
    page_models.answers["openai:gpt-6-luna"] = SPEND_LIMIT

    assert (await _ask_about_page()).startswith("No model answered your prompt.")
    assert page_models.names_asked == ["openai:gpt-6-luna"]


async def test_the_second_model_answers_when_the_first_is_set_empty(page_models, serve_page, monkeypatch, caplog):
    monkeypatch.setenv("DAIV_WEB_FETCH_MODEL_NAME", "")
    serve_page("PAGE")

    assert await _ask_about_page() == "SECOND ANSWER"
    assert _errors(caplog) == []


async def test_no_model_at_all_leaves_page_text_and_names_the_variables(page_models, serve_page, monkeypatch, caplog):
    monkeypatch.setenv("DAIV_WEB_FETCH_MODEL_NAME", "")
    monkeypatch.setenv("DAIV_WEB_FETCH_FALLBACK_MODEL_NAME", "")
    serve_page("PAGE")

    assert (await _ask_about_page()).startswith("No model answered your prompt.")

    [error] = _errors(caplog)
    assert "DAIV_WEB_FETCH_MODEL_NAME" in error


async def test_a_long_page_no_model_answered_is_cut_and_marked_as_a_part(page_models, serve_page, caplog):
    serve_page("a" * 10_000 + "z" * 30_000)
    page_models.answers = {FIRST_MODEL: SPEND_LIMIT, SECOND_MODEL: TIMED_OUT}

    result = await _ask_about_page()

    marker, text = result.split(f"\nContents of {PAGE_URL}:\n")
    assert marker == (
        "No model answered your prompt. This is only a part of the page: the first 10,000 of its 40,000 characters."
    )
    assert text == "a" * 10_000
    first_error, second_error = _errors(caplog)
    assert FIRST_MODEL in first_error and SECOND_MODEL not in first_error
    assert SECOND_MODEL in second_error and FIRST_MODEL not in second_error


async def test_a_short_page_no_model_answered_is_returned_whole(page_models, serve_page):
    serve_page("a" * 3_000)
    page_models.answers = {FIRST_MODEL: SPEND_LIMIT, SECOND_MODEL: ""}

    assert await _ask_about_page() == (
        f"No model answered your prompt. This is the whole page.\nContents of {PAGE_URL}:\n{'a' * 3_000}"
    )


@pytest.mark.parametrize(
    ("fragment", "marker"),
    [
        ("#minor", "No model answered your prompt. This is the whole #minor section."),
        ("#gone", "No model answered your prompt. The page has no #gone section. This is the whole page."),
    ],
)
async def test_page_text_no_model_answered_names_the_section_it_holds(page_models, serve_page, fragment, marker):
    serve_page(SPHINX_PAGE, content_type="text/html")
    page_models.answers = {FIRST_MODEL: SPEND_LIMIT, SECOND_MODEL: SPEND_LIMIT}

    result = await _ask_about_page(fragment=fragment)

    assert result.startswith(f"{marker}\nContents of {PAGE_URL}{fragment}:\n")


async def test_a_model_s_error_text_does_not_reach_the_agent(page_models, serve_page, caplog):
    serve_page("PAGE")
    page_models.answers[FIRST_MODEL] = SPEND_LIMIT
    page_models.unbuildable[SECOND_MODEL] = RuntimeError("no route to https://llm.internal.example")

    result = await _ask_about_page()

    assert "llm.internal.example" in caplog.text
    assert "llm.internal.example" not in result
    assert "quota" not in result


async def test_an_answer_is_cached_whichever_model_gave_it(page_models, serve_page):
    serve_page("PAGE")
    page_models.answers[FIRST_MODEL] = SPEND_LIMIT

    assert [await _ask_about_page(), await _ask_about_page()] == ["SECOND ANSWER", "SECOND ANSWER"]
    assert page_models.names_asked == [FIRST_MODEL, SECOND_MODEL]


async def test_page_text_no_model_answered_is_not_cached(page_models, serve_page):
    serve_page("PAGE")
    page_models.answers = {FIRST_MODEL: SPEND_LIMIT, SECOND_MODEL: SPEND_LIMIT}
    assert (await _ask_about_page()).startswith("No model answered your prompt.")

    page_models.answers[FIRST_MODEL] = "FIRST ANSWER"
    assert await _ask_about_page() == "FIRST ANSWER"


async def test_an_answer_that_cannot_be_cached_still_reaches_the_agent(page_models, serve_page, monkeypatch, caplog):
    serve_page("PAGE")
    monkeypatch.setattr(web_fetch_module, "_set_cached_response", Mock(side_effect=ConnectionError("cache is down")))

    assert await _ask_about_page() == "FIRST ANSWER"
    assert len(_errors(caplog)) == 1


async def test_the_logged_outcome_says_which_model_answered_if_any(page_models, serve_page, caplog):
    serve_page("PAGE")
    outcomes = []

    async def log_outcome(prompt: str) -> None:
        caplog.clear()
        await _ask_about_page(prompt)
        [outcome] = re.findall(r"\[web_fetch\] Tool result \(outcome=(\w+),", caplog.text)
        outcomes.append(outcome)

    with caplog.at_level("INFO", logger="daiv.tools"):
        await log_outcome("answered by the first")
        page_models.answers[FIRST_MODEL] = SPEND_LIMIT
        await log_outcome("answered by the second")
        page_models.answers[SECOND_MODEL] = SPEND_LIMIT
        await log_outcome("answered by neither")
        await log_outcome("")

    assert outcomes == ["summarised", "summarised_by_fallback", "unanswered", "raw"]


BLOCKED = "its host must resolve to public addresses only"
PUBLIC = "93.184.216.34"
PROXY = "http://proxy.internal:3128"


async def _fetch(url: str, *, proxy_url: str | None = None):
    return await web_fetch_module._PageFetcher(timeout_seconds=1, proxy_url=proxy_url).fetch(url)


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
        "https://admin.localhost/",
        "https://metadata.google.internal/",
        "https://service.local/",
    ],
)
async def test_fetch_url_text_refuses_internal_address_spellings(url):
    with pytest.raises(ValueError, match=BLOCKED):
        await _fetch(url)


@pytest.mark.parametrize(
    ("host", "address"), [("db", "172.18.0.2"), ("redis", "172.18.0.3"), ("sandbox", "172.18.0.4")]
)
async def test_fetch_url_text_refuses_names_that_resolve_internally(fake_dns, fake_network, host, address):
    fake_dns.add(host, address)

    with pytest.raises(ValueError, match=BLOCKED):
        await _fetch(f"https://{host}/")

    assert fake_network.connections == []


async def test_fetches_a_page_in_an_allowed_internal_network(fake_dns, fake_network, allow_internal_networks):
    allow_internal_networks("10.0.0.0/8")
    fake_dns.add("wiki.corp.internal", "10.1.2.3")

    _final_url, _content_type, body = await _fetch("https://wiki.corp.internal/")

    assert body == "ok"
    assert [connection.host for connection in fake_network.connections] == ["10.1.2.3"]


async def test_the_refusal_names_allowed_internal_addresses_once_an_internal_network_is_allowed(
    fake_dns, fake_network, allow_internal_networks
):
    allow_internal_networks("10.0.0.0/8")
    fake_dns.add("db.corp.example", "192.168.1.5")

    with pytest.raises(ValueError, match="its host must resolve to public or allowed internal addresses only"):
        await _fetch("https://db.corp.example/")


async def test_an_internal_page_is_refused_without_its_text_when_no_model_could_answer(
    fake_dns, fake_network, page_models
):
    fake_dns.add("wiki.corp.example", "10.1.2.3")
    page_models.answers = {FIRST_MODEL: SPEND_LIMIT, SECOND_MODEL: SPEND_LIMIT}

    result = await web_fetch_module.web_fetch_tool.ainvoke({"url": "https://wiki.corp.example/", "prompt": "P"})

    assert result.startswith("error: ") and BLOCKED in result
    assert "Contents of" not in result
    assert (fake_network.connections, page_models.asked) == ([], [])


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


async def test_redirect_to_the_same_url_is_reported_as_one(httpx_mock):
    httpx_mock.add_response(url="https://site.test/doc", status_code=302, headers={"location": "/doc"})

    with pytest.raises(ValueError, match="redirects to itself"):
        await _fetch("https://site.test/doc")

    assert len(httpx_mock.get_requests()) == 1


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


@pytest.mark.parametrize(
    "host", ["internal.test", "127.0.0.1.", "admin.localhost", "printer.local", "metadata.google.internal"]
)
async def test_proxied_fetch_checks_the_target_before_sending(fake_dns, httpx_mock, host):
    fake_dns.add("internal.test", "10.0.0.5")

    with pytest.raises(ValueError, match=BLOCKED):
        await _fetch(f"http://{host}:8080/", proxy_url=PROXY)

    assert httpx_mock.get_requests() == []


async def test_proxied_fetch_reaches_a_public_target(fake_dns, httpx_mock):
    fake_dns.add("public.test", PUBLIC)
    httpx_mock.add_response(url="https://public.test/", text="ok")

    _final_url, _content_type, body = await _fetch("https://public.test/", proxy_url=PROXY)

    assert body == "ok"
    assert fake_dns.lookups == ["public.test"]


async def test_proxied_fetch_refuses_a_name_the_worker_cannot_resolve(fake_dns, httpx_mock):
    with pytest.raises(ValueError, match=BLOCKED):
        await _fetch("https://intranet.corp/", proxy_url=PROXY)

    assert httpx_mock.get_requests() == []


async def test_a_name_that_does_not_resolve_is_refused_as_an_internal_one_is(fake_dns, fake_network):
    fake_dns.add("internal.test", "10.0.0.5")

    with pytest.raises(ValueError) as internal:
        await _fetch("https://internal.test/")
    with pytest.raises(ValueError) as unknown:
        await _fetch("https://unknown.test/")

    assert str(unknown.value).replace("unknown.test", "HOST") == str(internal.value).replace("internal.test", "HOST")


async def test_a_failed_connection_reaches_the_agent_without_the_raw_exception(fake_dns, fake_network, caplog):
    fake_dns.add("down.test", PUBLIC)
    fake_network.refuse(PUBLIC)

    with pytest.raises(ValueError) as failure:
        await _fetch("https://down.test/")

    assert str(failure.value) == "Failed to fetch https://down.test/: could not connect to the host"
    assert [record.exc_info is not None for record in caplog.records if record.levelname == "WARNING"] == [True]


async def test_a_timed_out_fetch_says_so_without_the_raw_exception(fake_dns, fake_network):
    fake_dns.add("slow.test", PUBLIC)
    fake_network.black_hole(PUBLIC)

    with pytest.raises(ValueError) as failure:
        await web_fetch_module._PageFetcher(timeout_seconds=0.2, proxy_url=None).fetch("https://slow.test/")

    assert str(failure.value) == "Failed to fetch https://slow.test/: the request timed out"


async def test_an_undecodable_body_reaches_the_agent_without_the_decoder_message(fake_dns, fake_network):
    fake_dns.add("site.test", PUBLIC)
    fake_network.respond(headers={"Content-Encoding": "gzip"}, body=b"not gzip at all")

    with pytest.raises(ValueError) as failure:
        await _fetch("https://site.test/")

    assert str(failure.value) == "Failed to decode the gzip response from https://site.test/"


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


@pytest.mark.parametrize("content_encoding", ["zstd", "br", "gzip, gzip"])
async def test_response_in_an_encoding_it_cannot_bound_is_refused(fake_dns, fake_network, content_encoding):
    fake_dns.add("site.test", PUBLIC)
    fake_network.respond(headers={"Content-Encoding": content_encoding}, body=os.urandom(64))

    with pytest.raises(ValueError, match=f"unsupported content encoding: {content_encoding}$"):
        await _fetch("https://site.test/")


@pytest.mark.parametrize(
    ("content_encoding", "body"),
    [
        ("", b"hello"),
        ("identity", b"hello"),
        ("UTF-8", b"hello"),
        ("none", b"hello"),
        ("binary", b"hello"),
        ("UTF-8, gzip", gzip.compress(b"hello")),
    ],
)
async def test_a_content_encoding_token_that_names_no_compression_is_ignored(
    fake_dns, fake_network, content_encoding, body
):
    fake_dns.add("site.test", PUBLIC)
    fake_network.respond(headers={"Content-Encoding": content_encoding}, body=body)

    _final_url, _content_type, page = await _fetch("https://site.test/")

    assert page == "hello"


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
