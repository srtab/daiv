from __future__ import annotations

import asyncio
import gzip
import io
import json
import os
import tarfile
import tracemalloc
import zlib
from unittest.mock import AsyncMock, Mock, patch

from django.core.cache import cache

import httpx
import openai
import pytest
from langchain_core.messages import AIMessage
from pydantic import SecretStr
from pytest_httpx import IteratorStream

from automation.agent.middlewares import web_fetch as web_fetch_module
from core.models import WebFetchAuthHeader

HTML = {"content-type": "text/html; charset=utf-8"}
MARKDOWN = {"content-type": "text/markdown; charset=utf-8"}
JSON = {"content-type": "application/json"}


@pytest.fixture(autouse=True)
def _clear_cache():
    cache.clear()


async def _web_fetch(url: str, prompt: str = "", **args) -> str:
    return await web_fetch_module.web_fetch_tool.ainvoke({"url": url, "prompt": prompt, **args})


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
    assert (result.media_type, result.text) == ("text/html", "<html><body>Hello, world!</body></html>")


async def test_fetch_url_text_cross_host_redirect_returns_special_tag(httpx_mock):
    httpx_mock.add_response(url="https://site.test", status_code=302, headers={"location": "https://other.test/path"})

    assert await _web_fetch("https://site.test", "x") == "<redirect_url>https://other.test/path</redirect_url>"


async def test_cross_host_redirect_keeps_the_requested_fragment(httpx_mock):
    httpx_mock.add_response(url="https://site.test/a", status_code=302, headers={"location": "https://other.test/b"})

    result = await _web_fetch("https://site.test/a#breaking", "x")

    assert result == "<redirect_url>https://other.test/b#breaking</redirect_url>"


async def test_fetch_url_text_same_host_redirect_is_followed(httpx_mock):
    httpx_mock.add_response(url="https://site.test", status_code=302, headers={"location": "/new-path"})
    httpx_mock.add_response(url="https://site.test/new-path", headers=HTML, text="<html><body>Redirected</body></html>")

    assert await _web_fetch("https://site.test") == "Contents of https://site.test:\nRedirected"


async def test_fetch_url_text_same_host_redirect_depth_limit(httpx_mock):
    for i in range(web_fetch_module._MAX_REDIRECTS + 1):
        httpx_mock.add_response(url=f"https://site.test/{i}", status_code=302, headers={"location": f"/{i + 1}"})

    with pytest.raises(ValueError, match="Too many redirects"):
        await web_fetch_module._PageFetcher(timeout_seconds=1, proxy_url=None).fetch("https://site.test/0")


@pytest.mark.parametrize(
    "url", ["not-a-url", "https://[bad", "http://[bad", "https://[bad]/x", "https://\u2100.example/"]
)
async def test_invalid_url_returns_message(caplog, url):
    with caplog.at_level("INFO", logger="daiv.tools"):
        result = await _web_fetch(url, "x")

    assert result == "error: Invalid URL. Provide a fully-formed http(s) URL (e.g., https://example.com)."
    assert caplog.messages == [f"[web_fetch] Tool result (outcome=invalid_url, chars={len(result)}, url={url})"]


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
    result = web_fetch_module._html_page(page, fragment, limit=999_999)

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
    result = web_fetch_module._html_page(page, fragment, limit=999_999)

    assert result.fragment_note == f"The page has no #{fragment} section."
    assert "body" in result.content


async def test_section_anchors_prefer_the_heading_permalink_over_a_cross_reference():
    page = (
        '<html><body><h3>Changes to <a href="#queryset-api"><code>QuerySet</code></a>'
        '<a class="headerlink" href="#changes-to-queryset">¶</a></h3></body></html>'
    )

    assert web_fetch_module._html_page(page, "", limit=0).anchors == ["#changes-to-queryset  Changes to QuerySet"]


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


async def test_fetch_url_text_injects_auth_headers(httpx_mock, monkeypatch):
    monkeypatch.setenv("DAIV_WEB_FETCH_AUTH_HEADERS", '{"example.com": {"X-API-Key": "sk-abc", "accept": "text/csv"}}')
    httpx_mock.add_response(url="https://example.com/api/v1/context", json={"result": "ok"})

    result = await _web_fetch("https://example.com/api/v1/context")

    [request] = httpx_mock.get_requests()
    assert request.headers["X-API-Key"] == "sk-abc"
    assert request.headers.get_list("accept") == ["text/csv"]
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
_REASONING_BLOCK = {"type": "reasoning", "summary": [], "encrypted_content": "gAAAAopaque"}


class _StubModels:
    """Stands in for ``get_model``: each model answers or raises what the test gives it, and every ask is recorded."""

    def __init__(self) -> None:
        self.answers: dict[str, str | list | Exception] = {FIRST_MODEL: "FIRST ANSWER", SECOND_MODEL: "SECOND ANSWER"}
        self.unbuildable: dict[str, Exception] = {}
        self.asked: list[tuple[str, list]] = []
        self.short_slot_waits: list[bool] = []

    @property
    def names_asked(self) -> list[str]:
        return [name for name, _messages in self.asked]

    def get_model(self, *, model: str, timeout: int, max_retries: int, short_slot_wait: bool = False) -> _StubModel:
        assert (timeout, max_retries) == (web_fetch_module.WEB_FETCH_MODEL_TIMEOUT_SECONDS, 0)
        self.short_slot_waits.append(short_slot_wait)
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
    def serve(text: str, *, content_type: str = "text/markdown") -> None:
        httpx_mock.add_response(url=PAGE_URL, headers={"content-type": content_type}, text=text, is_reusable=True)

    return serve


async def _ask_about_page(prompt: str = "What is it?", *, fragment: str = "", **args) -> str:
    return await _web_fetch(f"{PAGE_URL}{fragment}", prompt, **args)


def _errors(caplog) -> list[str]:
    return [
        record.getMessage() for record in caplog.records if record.name == "daiv.tools" and record.levelname == "ERROR"
    ]


async def test_the_second_model_is_not_asked_when_the_first_answers(page_models, serve_page, caplog):
    serve_page("PAGE")

    assert await _ask_about_page() == "FIRST ANSWER"
    assert page_models.names_asked == [FIRST_MODEL]
    assert _errors(caplog) == []


async def test_an_answer_keeps_only_the_text_of_its_content_blocks(page_models, serve_page):
    serve_page("PAGE")
    page_models.answers[FIRST_MODEL] = [_REASONING_BLOCK, {"type": "text", "text": "ANSWER", "phase": "final_answer"}]

    assert await _ask_about_page() == "ANSWER"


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


async def test_both_models_wait_only_briefly_for_a_busy_provider(page_models, serve_page):
    serve_page("PAGE")
    page_models.answers[FIRST_MODEL] = TIMED_OUT

    await _ask_about_page()

    assert page_models.names_asked == [FIRST_MODEL, SECOND_MODEL]
    assert page_models.short_slot_waits == [True, True]


async def test_the_second_model_answers_when_the_first_cannot_be_built(page_models, serve_page, caplog):
    serve_page("PAGE")
    page_models.unbuildable[FIRST_MODEL] = NO_KEY

    assert await _ask_about_page() == "SECOND ANSWER"

    [error] = _errors(caplog)
    assert FIRST_MODEL in error


async def test_a_fallback_set_empty_leaves_only_the_first_model(page_models, serve_page, monkeypatch, caplog):
    monkeypatch.setenv("DAIV_WEB_FETCH_FALLBACK_MODEL_NAME", "")
    serve_page("PAGE")
    page_models.answers[FIRST_MODEL] = SPEND_LIMIT

    assert (await _ask_about_page()).startswith("No model answered your prompt.")
    assert page_models.names_asked == [FIRST_MODEL]
    assert len(_errors(caplog)) == 1


@pytest.mark.django_db(transaction=True)
async def test_a_bare_name_and_its_full_spec_are_the_same_model(page_models, serve_page, monkeypatch, caplog):
    monkeypatch.setenv("DAIV_WEB_FETCH_MODEL_NAME", "gpt-6-luna")
    monkeypatch.setenv("DAIV_WEB_FETCH_FALLBACK_MODEL_NAME", "openai:gpt-6-luna")
    serve_page("PAGE")
    page_models.answers["openai:gpt-6-luna"] = SPEND_LIMIT

    assert (await _ask_about_page()).startswith("No model answered your prompt.")
    assert page_models.names_asked == ["openai:gpt-6-luna"]
    assert len(_errors(caplog)) == 1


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
        "No model answered your prompt. This is only a part of the page: the first 10,000 of its 40,000 characters. "
        "To read on, call web_fetch again with the same URL and start_index=10000 and an empty prompt."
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


async def test_an_answer_is_cached_by_its_prompt(page_models, serve_page):
    serve_page("PAGE")

    assert [await _ask_about_page("P1"), await _ask_about_page("P1")] == ["FIRST ANSWER", "FIRST ANSWER"]
    assert page_models.names_asked == [FIRST_MODEL]

    await _ask_about_page("P2")
    assert page_models.names_asked == [FIRST_MODEL, FIRST_MODEL]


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


@pytest.mark.parametrize("call", ["aget", "aset"])
async def test_a_cache_that_fails_costs_only_the_cache(page_models, serve_page, monkeypatch, caplog, call):
    serve_page("PAGE")
    monkeypatch.setattr(cache, call, AsyncMock(side_effect=ConnectionError("cache is down")))

    assert await _ask_about_page() == "FIRST ANSWER"
    assert len(_errors(caplog)) == 2


async def test_the_outcome_says_which_model_answered_if_any(page_models, serve_page):
    serve_page("PAGE")

    async def outcome(prompt: str) -> str:
        return (await web_fetch_module._web_fetch(PAGE_URL, prompt)).outcome

    assert await outcome("answered by the first") == "summarised"
    page_models.answers[FIRST_MODEL] = SPEND_LIMIT
    assert await outcome("answered by the second") == "summarised_by_fallback"
    page_models.answers[SECOND_MODEL] = SPEND_LIMIT
    assert await outcome("answered by neither") == "unanswered"
    assert await outcome("") == "raw"


def _numbered(size: int) -> str:
    """``size`` characters in one line, each ten of them naming their own position."""
    return "".join(f"{position:09d}." for position in range(0, size, 10))


LONG_TEXT = _numbered(120_000)
LONG_PAGE = f"<html><body><nav>Menu</nav><main>{LONG_TEXT}</main></body></html>"
ONE_LINE_JSON = json.dumps({"id": _numbered(199_990)})
NO_ANSWER = {FIRST_MODEL: SPEND_LIMIT, SECOND_MODEL: SPEND_LIMIT}


@pytest.fixture
def max_content(monkeypatch):
    """Sets the web fetch max content setting."""
    return lambda chars: monkeypatch.setenv("DAIV_WEB_FETCH_MAX_CONTENT_CHARS", str(chars))


def _asked_about(models: _StubModels) -> str:
    """The page text that the last model asked was given."""
    return models.asked[-1][1][-1].content.split("<PageContent>\n")[1].split("\n</PageContent>")[0]


async def test_a_long_page_is_answered_from_its_first_part(page_models, serve_page):
    serve_page(LONG_PAGE, content_type="text/html")

    assert await _ask_about_page() == (
        "Note: This answer covers only a part of the page: the first 50,000 of its 120,000 characters. To read on, "
        "call web_fetch again with the same URL and start_index=50000; an empty prompt gives the text itself.\n"
        "FIRST ANSWER"
    )
    assert _asked_about(page_models) == LONG_TEXT[:50_000]


async def test_a_long_page_without_a_question_gives_its_first_part(page_models, serve_page):
    serve_page(LONG_PAGE, content_type="text/html")

    assert await _ask_about_page("") == (
        "Note: This is only a part of the page: the first 50,000 of its 120,000 characters. To read on, call "
        f"web_fetch again with the same URL and start_index=50000.\nContents of {PAGE_URL}:\n{LONG_TEXT[:50_000]}"
    )
    assert page_models.asked == []


async def test_any_part_of_a_long_page_is_read_without_a_new_request(page_models, serve_page, httpx_mock):
    serve_page(LONG_PAGE, content_type="text/html")
    page_models.answers = NO_ANSWER

    first = await _ask_about_page()
    last = await _ask_about_page("", start_index=110_000)

    assert first.endswith(f":\n{LONG_TEXT[:10_000]}")
    assert "the first 10,000 of its 120,000 characters" in first and "start_index=10000" in first
    note, text = last.split(f"\nContents of {PAGE_URL}:\n")
    assert text == LONG_TEXT[110_000:]
    assert "characters 110,000 to 120,000 of its 120,000. It ends there" in note
    assert len(httpx_mock.get_requests()) == 1


async def test_a_question_about_another_part_is_answered_from_it(page_models, serve_page):
    serve_page(LONG_PAGE, content_type="text/html")
    await _ask_about_page()

    result = await _ask_about_page(start_index=50_000)

    assert _asked_about(page_models) == LONG_TEXT[50_000:100_000]
    assert "characters 50,000 to 100,000 of its 120,000" in result and "start_index=100000" in result


async def test_no_model_answering_about_another_part_gives_the_start_of_that_part(page_models, serve_page):
    serve_page(LONG_PAGE, content_type="text/html")
    page_models.answers = NO_ANSWER

    result = await _ask_about_page(start_index=50_000)

    assert result.endswith(f":\n{LONG_TEXT[50_000:60_000]}")


@pytest.mark.parametrize(("start_index", "expected"), [(120_000, "error: "), (-5, "Note: ")])
async def test_a_start_outside_the_text(page_models, serve_page, start_index, expected):
    serve_page(LONG_PAGE, content_type="text/html")

    result = await _ask_about_page("", start_index=start_index)

    assert result.startswith(expected) and "120,000 characters" in result


async def test_a_long_file_is_given_in_parts_that_stay_in_the_conversation(httpx_mock, max_content):
    max_content(200_000)
    httpx_mock.add_response(headers=JSON, text=ONE_LINE_JSON)

    text = await _web_fetch("https://api.test/all.json", "What is it?")

    assert "the first 70,000 of its 200,000 characters" in text and text.endswith(f":\n{ONE_LINE_JSON[:70_000]}")


async def test_a_page_longer_than_the_model_reads_is_given_in_parts_that_stay_in_the_conversation(
    page_models, serve_page, max_content
):
    """deepagents moves a result of 80,000 characters to a file, which not every agent can read."""
    max_content(200_000)
    headings = "".join(f"<h2 id='{i}-{'x' * 200}'>{'y' * 200}</h2>" for i in range(60))
    serve_page(f"<main>{LONG_TEXT}{headings}</main>", content_type="text/html")

    text = await _ask_about_page("")

    assert "start_index=70000" in text and LONG_TEXT[:70_000] in text and "- ... and " in text
    assert len(text) < 80_000
    assert await _ask_about_page() == "FIRST ANSWER"


@pytest.mark.parametrize(
    ("url", "content_type", "text"),
    [
        pytest.param("https://raw.test/app.py", "text/plain", 'PAGE = "<html>"\r\n\n\tx = 1  \n', id="python"),
        pytest.param("https://api.test/item", "application/json; charset=utf-8", '{"a":  "<html>"}\n', id="json"),
        pytest.param("https://raw.test/README.md", "text/plain", "# Title\n\n* a_b\n", id="md-as-plain-text"),
        pytest.param("https://site.test/README.md?raw=1", "text/markdown", "# Title\n", id="md-as-markdown"),
        pytest.param("https://site.test/logo.svg", "image/svg+xml", "<svg><title>BMW</title></svg>", id="svg"),
        pytest.param("https://feeds.test/all", "application/octet-stream", '<?xml version="1.0"?><rss/>', id="no-type"),
        pytest.param("https://raw.test/cars.txt", "text/plain", "BMW\n", id="starts-like-a-bitmap"),
        pytest.param("https://raw.test/index.html", "text/plain", "<!DOCTYPE html><html></html>", id="html-source"),
    ],
)
async def test_a_file_reaches_the_agent_word_for_word(page_models, httpx_mock, caplog, url, content_type, text):
    httpx_mock.add_response(url=url, headers={"content-type": content_type}, content=text.encode())

    with caplog.at_level("INFO", logger="daiv.tools"):
        assert await _web_fetch(url, "What is it?") == f"Contents of the file {url}:\n{text}"

    assert page_models.asked == []
    assert "(outcome=raw, " in caplog.text


@pytest.mark.parametrize(
    "body",
    [
        pytest.param("caf\u00e9\n".encode("utf-16"), id="utf-16-with-its-mark"),
        pytest.param("caf\u00e9\n".encode(), id="utf-8"),
    ],
)
async def test_a_text_file_is_decoded_by_its_bytes(httpx_mock, body):
    httpx_mock.add_response(url="https://raw.test/a.txt", headers={"content-type": "text/plain"}, content=body)

    assert (await _web_fetch("https://raw.test/a.txt")).endswith(":\ncaf\u00e9\n")


@pytest.mark.parametrize(
    ("content_type", "text", "expected"),
    [
        pytest.param("text/html", "<p>ol\u00e1 mundo</p>", ":\nol\ufffd mundo", id="page"),
        pytest.param(
            "", "<html><body><p>ol\u00e1 mundo</p></body></html>", ":\nol\ufffd mundo", id="page-without-a-type"
        ),
        pytest.param("application/x-sh", "echo ol\u00e1\n", ":\necho ol\ufffd\n", id="script"),
    ],
)
async def test_text_in_an_undeclared_encoding_is_still_text(httpx_mock, content_type, text, expected):
    httpx_mock.add_response(headers={"content-type": content_type}, content=text.encode("latin-1"))

    assert (await _web_fetch("https://old.test/")).endswith(expected)


async def test_any_part_of_a_file_in_one_line_is_read(page_models, httpx_mock):
    httpx_mock.add_response(url="https://api.test/all.json", text=ONE_LINE_JSON, headers=JSON)
    size = len(ONE_LINE_JSON)

    first = await _web_fetch("https://api.test/all.json", "What is it?")
    last = await _web_fetch("https://api.test/all.json", "What is it?", start_index=size - 100)

    assert "\n" not in ONE_LINE_JSON and size == 200_000
    assert first == (
        "Note: This is only a part of the file: the first 50,000 of its 200,000 characters. To read on, call "
        "web_fetch again with the same URL and start_index=50000.\n"
        f"Contents of the file https://api.test/all.json:\n{ONE_LINE_JSON[:50_000]}"
    )
    assert last.endswith(f":\n{ONE_LINE_JSON[-100:]}")
    assert page_models.asked == []
    assert len(httpx_mock.get_requests()) == 1


@pytest.mark.parametrize(
    ("body", "kept", "dropped"),
    [
        pytest.param(
            "<nav>MENU</nav><main><h1>T</h1>BODY</main><footer>FOOT</footer>", ["BODY"], ["MENU", "FOOT"], id="main"
        ),
        pytest.param("<nav>MENU</nav><div role='main'>BODY</div>", ["BODY"], ["MENU"], id="main-role"),
        pytest.param("<nav>MENU</nav><article>BODY</article>", ["BODY"], ["MENU"], id="one-article"),
        pytest.param(
            "<nav>MENU</nav><article>A1</article><article>A2</article><article>A3</article>",
            ["MENU", "A1", "A2", "A3"],
            [],
            id="several-articles",
        ),
        pytest.param("<main> <div></div></main><p>BODY</p>", ["BODY"], [], id="empty-main"),
    ],
)
async def test_an_html_page_is_read_by_its_main_content(serve_page, body, kept, dropped):
    serve_page(f"<html><body>{body}</body></html>", content_type="text/html")

    result = await _ask_about_page("")

    assert [text for text in [*kept, *dropped] if text in result] == kept


LONE_ARTICLE_NOTE = (
    "Only the page's <article> was read: 5 characters of text outside it, besides menus, sidebars, header and "
    "footer, were left out. "
)
TEASER_PAGE = "<body><article>TEASER</article><div>OTHER</div></body>"


async def test_text_left_out_around_a_lone_article_is_said_so(page_models, serve_page):
    serve_page(TEASER_PAGE, content_type="text/html")

    whole = f"Note: {LONE_ARTICLE_NOTE}This is the whole article.\n"
    assert await _ask_about_page() == f"{whole}FIRST ANSWER"
    assert (await _ask_about_page("")).split() == f"{whole}Contents of {PAGE_URL}:\nTEASER".split()
    assert (await _ask_about_page("", fragment="#gone")).startswith(
        f"Note: The page has no #gone section. {LONE_ARTICLE_NOTE}This is the whole article.\n"
    )


async def test_a_part_of_a_lone_article_says_what_was_left_out_around_it(serve_page, max_content):
    max_content(3)
    serve_page(TEASER_PAGE, content_type="text/html")

    assert (await _ask_about_page("")).startswith(
        f"Note: {LONE_ARTICLE_NOTE}This is only a part of the article: the first 3 of its "
    )


@pytest.mark.parametrize(
    "body",
    [
        pytest.param(
            "<head><title>TITLE</title><style>a{}</style></head><header>TOP</header><nav>MENU</nav><!-- NOTE -->"
            "<article>BODY</article><aside>SIDE</aside><div role='navigation'>MORE</div><script>run()</script>"
            "<noscript>ENABLE</noscript><footer>FOOT</footer>",
            id="only-page-furniture",
        ),
        pytest.param("<main>BODY</main><div>OTHER</div>", id="main"),
        pytest.param("<article role='main'>BODY</article><div>OTHER</div>", id="article-marked-as-main"),
        pytest.param("<article> </article><div>BODY</div>", id="empty-article"),
    ],
)
async def test_nothing_is_said_when_no_content_was_left_out(serve_page, body):
    serve_page(f"<html>{body}</html>", content_type="text/html")

    assert (await _ask_about_page("")).split() == ["Contents", "of", f"{PAGE_URL}:", "BODY"]


async def test_a_long_html_page_lists_the_sections_of_its_main_content(page_models, serve_page, max_content):
    max_content(10)
    serve_page(
        SPHINX_PAGE.replace('<section id="s-features">', "<h2 id='menu'>Menu</h2><main>"), content_type="text/html"
    )

    listed = (
        "\n\n---\nSections to read alone, by adding the anchor to the URL as a #fragment:\n"
        "- #features  Features\n- #minor  Minor\n- #removed  Removed"
    )
    assert (await _ask_about_page()).endswith(f"\nFIRST ANSWER{listed}")
    assert (await _ask_about_page("")).endswith(listed)
    assert (await _ask_about_page("", fragment="#gone")).startswith("Note: The page has no #gone section. This is only")


@pytest.mark.parametrize(
    ("fragment", "listed"),
    [
        pytest.param("#features", "Subsections to read alone", id="lists-its-subsections"),
        pytest.param("#removed", "", id="no-subsections"),
    ],
)
async def test_a_long_section_is_read_in_parts_and_lists_only_its_subsections(
    serve_page, max_content, fragment, listed
):
    max_content(5)
    serve_page(SPHINX_PAGE, content_type="text/html")

    result = await _ask_about_page("", fragment=fragment)

    assert f"only a part of the {fragment} section: the first 5 of its " in result
    assert listed in result and f"- {fragment}  " not in result and "- #removed" not in result


async def test_asks_for_markdown_and_answers_about_it(page_models, httpx_mock):
    httpx_mock.add_response(
        url=PAGE_URL, match_headers={"Accept": "text/markdown, */*;q=0.9"}, headers=MARKDOWN, text="# Title\n\nBODY"
    )

    assert await _ask_about_page() == "FIRST ANSWER"
    assert _asked_about(page_models) == "# Title\n\nBODY"


async def test_a_site_with_only_html_is_answered_about(page_models, serve_page):
    serve_page("<html><body><h1>Title</h1></body></html>", content_type="text/html")

    assert await _ask_about_page() == "FIRST ANSWER"
    assert _asked_about(page_models).strip() == "# Title"


MARKDOWN_TEXT = """---
title: Not a heading
---
# Guide

Intro.

## What's new in 6.0?

News.

```sh
# not a heading
```

### Models ###

Models news.

## Fixes

First fixes.

## Fixes

Second fixes.

<a name="legacy"></a>

## Removed [\u00b6](#gone-in-6 "Link")

Removed things.

Closing {#closing}
-------

The end.
"""


@pytest.mark.parametrize(
    ("fragment", "start", "end"),
    [
        pytest.param("whats-new-in-60", "## What's new", "Models news.\n\n", id="with-its-subsections"),
        pytest.param("models", "### Models ###", "Models news.\n\n", id="subsection"),
        pytest.param("fixes-1", "## Fixes\n\nSecond", "</a>\n\n", id="repeated-heading"),
        pytest.param("legacy", "## Removed", "Removed things.\n\n", id="anchor-above-the-heading"),
        pytest.param("gone-in-6", "## Removed", "Removed things.\n\n", id="permalink"),
        pytest.param("closing", "Closing {#closing}\n---", "The end.\n", id="underlined-to-the-end"),
        pytest.param("gu%69de", "# Guide", "The end.\n", id="percent-encoded"),
    ],
)
@pytest.mark.parametrize("url", ["https://site.test/guide", "https://raw.test/guide.md"], ids=["page", "file"])
async def test_a_named_section_of_a_markdown_text(httpx_mock, url, fragment, start, end):
    httpx_mock.add_response(url=url, headers=MARKDOWN, text=MARKDOWN_TEXT)

    text = (await _web_fetch(f"{url}#{fragment}")).partition(f"{url}#{fragment}:\n")[2]

    assert text.startswith(start) and text.endswith(end)
    assert text in MARKDOWN_TEXT


@pytest.mark.parametrize(
    "opening", ["- ```sh\n  # setup\n  ```", "1. ~~~\n   # setup\n   ~~~", "- 2) ```\n     # setup\n     ```"]
)
async def test_a_code_block_opened_on_a_list_line_hides_no_heading(httpx_mock, opening):
    httpx_mock.add_response(
        url="https://raw.test/a.md", headers=MARKDOWN, text=f"# A\n\n{opening}\n\n## B\n\nB text\n", is_reusable=True
    )

    assert (await _web_fetch("https://raw.test/a.md#b")).endswith("#b:\n## B\n\nB text\n")
    assert "has no #setup section" in await _web_fetch("https://raw.test/a.md#setup")


@pytest.mark.parametrize(
    ("fragment", "start"),
    [
        pytest.param("install", "## Install\n", id="linked-from-an-earlier-heading"),
        pytest.param("v120", "## [1.2.0](#v120)\n", id="link-that-is-the-whole-title"),
    ],
)
async def test_a_link_names_its_heading_only_when_it_is_the_whole_title(httpx_mock, fragment, start):
    text = "## See [Install](#install) first\n\nx\n\n## Install\n\nbody\n\n## [1.2.0](#v120)\n\nnews\n"
    httpx_mock.add_response(url="https://raw.test/a.md", headers=MARKDOWN, text=text)

    assert f"#{fragment}:\n{start}" in await _web_fetch(f"https://raw.test/a.md#{fragment}")


@pytest.mark.parametrize("fragment", ["not-a-heading", "title-not-a-heading", "intro"])
async def test_a_markdown_file_without_the_section_is_given_whole(httpx_mock, fragment):
    httpx_mock.add_response(url="https://raw.test/guide.md", headers=MARKDOWN, text=MARKDOWN_TEXT)

    assert await _web_fetch(f"https://raw.test/guide.md#{fragment}") == (
        f"Note: The file has no #{fragment} section. This is the whole file.\n"
        f"Contents of the file https://raw.test/guide.md#{fragment}:\n{MARKDOWN_TEXT}"
    )


async def test_a_long_markdown_page_lists_its_sections_and_a_file_does_not(httpx_mock, max_content):
    max_content(40)
    httpx_mock.add_response(headers=MARKDOWN, text=MARKDOWN_TEXT, is_reusable=True)

    page = await _web_fetch("https://site.test/guide")
    file = await _web_fetch("https://raw.test/guide.md")

    assert page.partition("#fragment:\n")[2].splitlines() == [
        "- #guide  Guide",
        "- #whats-new-in-60  What's new in 6.0?",
        "- #models  Models",
        "- #fixes  Fixes",
        "- #fixes-1  Fixes",
        "- #gone-in-6  Removed \u00b6",
        "- #closing  Closing",
    ]
    assert file.endswith(MARKDOWN_TEXT[:40])


@pytest.mark.parametrize(
    "hostile",
    [
        pytest.param("# " + "{#<a " * 200_000 + "\n" + "<a> " * 200_000 + "x\n", id="one-heading"),
        pytest.param('<a id="a">\n' * 200_000, id="anchor-lines"),
    ],
)
async def test_megabytes_of_unfinished_markup_do_not_hold_up_the_worker(httpx_mock, hostile):
    httpx_mock.add_response(headers=MARKDOWN, text=f"{hostile}\n# End\n")

    async with asyncio.timeout(10):
        assert (await _web_fetch("https://raw.test/a.md#end")).endswith("#end:\n# End\n")


async def test_a_section_the_markdown_lacks_is_read_from_the_html(page_models, httpx_mock):
    httpx_mock.add_response(match_headers={"Accept": "text/markdown, */*;q=0.9"}, headers=MARKDOWN, text="# Releases")
    httpx_mock.add_response(match_headers={"Accept": "text/html, */*;q=0.9"}, headers=HTML, text=SPHINX_PAGE)

    result = await _ask_about_page("", fragment="#s-removed")
    again = await _ask_about_page("", fragment="#s-minor")

    assert "removed body" in result and "new feature body" not in result
    assert "minor body" in again and "Note:" not in again
    assert len(httpx_mock.get_requests()) == 2


@pytest.mark.parametrize(
    "html",
    [
        pytest.param({"headers": HTML, "text": SPHINX_PAGE}, id="html-without-it-either"),
        pytest.param({"status_code": 500}, id="no-html"),
        pytest.param({"headers": MARKDOWN, "text": "# Releases"}, id="markdown-again"),
        pytest.param({"status_code": 302, "headers": {"location": "https://other.test/"}}, id="html-elsewhere"),
        pytest.param({"status_code": 302, "headers": {"location": "https://[bad"}}, id="html-at-a-malformed-address"),
        pytest.param({"headers": HTML, "text": "<html><body>" + "<div>" * 3_000}, id="html-too-deep-to-convert"),
    ],
)
async def test_a_section_in_neither_form_gives_the_whole_markdown_page(httpx_mock, html):
    httpx_mock.add_response(match_headers={"Accept": "text/markdown, */*;q=0.9"}, headers=MARKDOWN, text="# Releases")
    httpx_mock.add_response(match_headers={"Accept": "text/html, */*;q=0.9"}, **html)

    assert await _ask_about_page("", fragment="#nope") == (
        f"Note: The page has no #nope section. This is the whole page.\nContents of {PAGE_URL}#nope:\n# Releases"
    )


SECTIONS_AROUND_MAIN = """<html><body><h2 id="news">News</h2><p>NEWS</p>
<main><h2 id="usage">Usage</h2><p>USAGE</p><h2 id="last">Last</h2><p>LAST</p></main>
<footer><p>FOOT</p></footer></body></html>"""


@pytest.mark.parametrize(
    ("fragment", "kept"),
    [
        pytest.param("#usage", ["USAGE"], id="inside"),
        pytest.param("#last", ["LAST"], id="last-one-without-the-footer"),
        pytest.param("#news", ["NEWS"], id="outside"),
        pytest.param("#nope", ["USAGE", "LAST"], id="missing"),
    ],
)
async def test_a_named_section_in_or_outside_the_main_content(serve_page, fragment, kept):
    serve_page(SECTIONS_AROUND_MAIN, content_type="text/html")

    result = await _ask_about_page("", fragment=fragment)

    assert [text for text in ("NEWS", "USAGE", "LAST", "FOOT") if text in result] == kept
    assert ("Note: The page has no #nope section. This is the whole page." in result) == (fragment == "#nope")


async def test_an_answer_about_a_page_without_the_section_says_so(page_models, serve_page):
    serve_page(SECTIONS_AROUND_MAIN, content_type="text/html")

    assert await _ask_about_page(fragment="#nope") == (
        "Note: The page has no #nope section. This is the whole page.\nFIRST ANSWER"
    )


async def test_a_fragment_on_a_file_without_sections_is_ignored_and_said_so(httpx_mock):
    httpx_mock.add_response(url="https://raw.test/CHANGES.rst", headers={"content-type": "text/plain"}, text="TEXT")

    assert await _web_fetch("https://raw.test/CHANGES.rst#v5-0", "x") == (
        "Note: #v5-0 was ignored: only HTML pages and Markdown can be narrowed to a section. This is the whole file.\n"
        "Contents of the file https://raw.test/CHANGES.rst#v5-0:\nTEXT"
    )


def _tar_gz() -> bytes:
    archive = io.BytesIO()
    with tarfile.open(fileobj=archive, mode="w:gz") as tar:
        tar.addfile(tarfile.TarInfo("README"), io.BytesIO())
    return archive.getvalue()


@pytest.mark.parametrize(
    ("content_type", "body", "file_type"),
    [
        pytest.param("application/pdf", b"%PDF-1.7\n%\xe2\xe3\xcf\xd3\n1 0 obj", "application/pdf", id="pdf"),
        pytest.param("text/html", b"%PDF-1.4\nplain letters", "application/pdf", id="pdf-called-html"),
        pytest.param("application/x-gzip", _tar_gz(), "application/gzip", id="tar-gz"),
        pytest.param(
            "text/plain; charset=iso-8859-1", b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR", "image/png", id="png-called-text"
        ),
        pytest.param("application/x-thing", b"\x01\x00\xff\xfe", "application/x-thing", id="only-its-declared-type"),
        pytest.param("text/plain", b"\x01\x00\xff\xfe", "application/octet-stream", id="unknown-called-text"),
    ],
)
async def test_a_binary_file_is_named_and_not_shown(page_models, httpx_mock, caplog, content_type, body, file_type):
    httpx_mock.add_response(url=PAGE_URL, headers={"content-type": content_type}, content=body)

    with caplog.at_level("INFO", logger="daiv.tools"):
        result = await _ask_about_page()

    assert result == f"error: {PAGE_URL} is a binary file ({file_type}), which web_fetch can't read."
    assert page_models.asked == []
    assert caplog.messages[-1] == (
        f"[web_fetch] Tool result (outcome=unreadable, chars={len(result)}, url={PAGE_URL}, reason={file_type}, "
        "status=200)"
    )


async def test_another_question_about_a_page_makes_no_new_request(page_models, serve_page, httpx_mock):
    serve_page("<html><body>PAGE</body></html>", content_type="text/html")

    await _ask_about_page("One?")
    await _ask_about_page("Two?")

    assert page_models.names_asked == [FIRST_MODEL, FIRST_MODEL]
    assert len(httpx_mock.get_requests()) == 1


@pytest.mark.parametrize(
    ("response", "logged"),
    [
        pytest.param({"status_code": 404}, "reason=http_status, status=404", id="not-found"),
        pytest.param(httpx.ReadTimeout("slow"), "reason=timeout", id="timeout"),
        pytest.param(httpx.ConnectError("refused"), "reason=connection_failed", id="connection"),
        pytest.param({"content": b"x" * (11 * 1024 * 1024)}, "reason=response_too_large, status=200", id="over-10-mib"),
        pytest.param(
            {"status_code": 301, "headers": {"location": PAGE_URL}}, "reason=redirect_loop, status=301", id="loop"
        ),
        pytest.param(
            {"status_code": 302, "headers": {"location": "https://[bad"}},
            "reason=invalid_url, status=302",
            id="malformed-redirect",
        ),
    ],
)
async def test_a_fetch_without_a_page_logs_why(httpx_mock, caplog, response, logged):
    if isinstance(response, Exception):
        httpx_mock.add_exception(response)
    else:
        httpx_mock.add_response(url=PAGE_URL, **response)

    with caplog.at_level("INFO", logger="daiv.tools"):
        result = await _ask_about_page()

    assert result.startswith("error: Failed to fetch URL: ")
    assert caplog.messages[-1] == (
        f"[web_fetch] Tool result (outcome=fetch_error, chars={len(result)}, url={PAGE_URL}, {logged})"
    )


async def test_an_unexpected_error_reaches_only_the_log(serve_page, monkeypatch, caplog):
    serve_page("<html><body>PAGE</body></html>", content_type="text/html")
    monkeypatch.setattr(web_fetch_module, "_to_markdown", Mock(side_effect=RuntimeError("/srv/internal/path")))

    with caplog.at_level("INFO", logger="daiv.tools"):
        result = await _ask_about_page()

    assert result == f"error: Failed to fetch URL: {PAGE_URL} could not be read"
    assert "/srv/internal/path" in caplog.text and "reason=unexpected" in caplog.text


async def test_a_page_of_an_internal_network_is_not_served_once_the_network_is_removed(
    fake_dns, fake_network, allow_internal_networks, page_models
):
    fake_dns.add("wiki.corp.example", "10.1.2.3")
    fake_network.respond(headers={"Content-Type": "text/markdown"}, body=b"INTERNAL")
    url = "https://wiki.corp.example/"
    allow_internal_networks("10.0.0.0/8", "192.168.0.0/16")
    assert "INTERNAL" in await _web_fetch(url)
    assert await _web_fetch(url, "P") == "FIRST ANSWER"
    allow_internal_networks("192.168.0.0/16", "10.0.0.0/8")
    assert "INTERNAL" in await _web_fetch(url)
    assert len(fake_network.connections) == 1

    allow_internal_networks("192.168.0.0/16")

    for prompt in ("", "P"):
        assert BLOCKED_BUT_ALLOWED in await _web_fetch(url, prompt)


async def test_a_page_is_fetched_again_once_its_auth_headers_change(httpx_mock, page_models, monkeypatch):
    httpx_mock.add_response(url=PAGE_URL, headers=MARKDOWN, text="PROTECTED", match_headers={"X-API-Key": "sk-abc"})
    headers = {"example.com": {"X-API-Key": SecretStr("sk-abc")}}
    monkeypatch.setattr(WebFetchAuthHeader, "get_cached", lambda: headers)
    assert "PROTECTED" in await _ask_about_page("")
    assert await _ask_about_page("P") == "FIRST ANSWER"

    headers.clear()
    httpx_mock.add_response(url=PAGE_URL, status_code=401, is_reusable=True)

    for prompt in ("", "P"):
        assert "status code 401" in await _ask_about_page(prompt)


async def test_a_prompt_cannot_name_the_networks_an_answer_was_cached_under(
    fake_dns, fake_network, allow_internal_networks, page_models
):
    fake_dns.add("wiki.corp.example", "10.1.2.3")
    fake_network.respond(headers={"Content-Type": "text/markdown"}, body=b"INTERNAL")
    allow_internal_networks("10.0.0.0/8")
    assert await _web_fetch("https://wiki.corp.example/", "P") == "FIRST ANSWER"
    allow_internal_networks()

    assert BLOCKED in await _web_fetch("https://wiki.corp.example/", "P\n10.0.0.0/8")


BLOCKED = "its host must resolve to public addresses only"
BLOCKED_BUT_ALLOWED = "its host must resolve to public or allowed internal addresses only"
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

    assert (await _fetch("https://wiki.corp.internal/")).text == "ok"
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

    assert (await _fetch("https://site.test/")).text == "ok"
    assert [str(request.url) for request in httpx_mock.get_requests()] == [
        "https://site.test/",
        "https://site.test/new",
    ]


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

    assert (await _fetch("http://public.test/")).text == "ok"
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

    assert (await _fetch("https://public.test/", proxy_url=PROXY)).text == "ok"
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

    body = (await _fetch("https://site.test/")).text

    assert body == "café"


async def test_requests_only_encodings_it_can_decode_within_the_cap(fake_dns, fake_network):
    fake_dns.add("site.test", PUBLIC)

    await _fetch("https://site.test/")

    assert fake_network.connections[0].header("accept-encoding") == "gzip, deflate"


async def test_gzip_response_is_decoded(fake_dns, fake_network):
    fake_dns.add("site.test", PUBLIC)
    fake_network.respond(headers={"Content-Encoding": "gzip"}, body=gzip.compress(b"hello"))

    body = (await _fetch("https://site.test/")).text

    assert body == "hello"


@pytest.mark.parametrize("wbits", [zlib.MAX_WBITS, -zlib.MAX_WBITS], ids=["zlib-wrapped", "raw"])
async def test_deflate_response_is_decoded(fake_dns, fake_network, wbits):
    compressor = zlib.compressobj(wbits=wbits)
    fake_dns.add("site.test", PUBLIC)
    fake_network.respond(
        headers={"Content-Encoding": "deflate"}, body=compressor.compress(b"hello") + compressor.flush()
    )

    body = (await _fetch("https://site.test/")).text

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

    page = (await _fetch("https://site.test/")).text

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
