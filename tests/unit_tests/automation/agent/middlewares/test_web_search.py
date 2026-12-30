import asyncio
import json
import threading
from datetime import UTC, date, datetime
from types import SimpleNamespace
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock, PropertyMock, patch
from urllib.parse import quote, urlsplit
from zoneinfo import ZoneInfo

from django.utils import timezone

import httpx
import pytest
from ddgs.engines import ENGINES
from ddgs.exceptions import DDGSException, TimeoutException
from ddgs.http_client import HttpClient
from pydantic import SecretStr

from automation.agent.middlewares.web_search import (
    WEB_SEARCH_SYSTEM_PROMPT,
    WebSearchConfigurationError,
    WebSearchMiddleware,
    web_search_tool,
)

if TYPE_CHECKING:
    from collections.abc import Callable


Page = tuple[int, str]


class FakeEngines:
    """The engines' sites: each gives the page a test sets, and refuses the request until then."""

    HOSTS = {
        "search.brave.com": "brave",
        "html.duckduckgo.com": "duckduckgo",
        "www.mojeek.com": "mojeek",
        "www.startpage.com": "startpage",
        "search.yahoo.com": "yahoo",
        "en.wikipedia.org": "wikipedia",
        "grokipedia.com": "grokipedia",
    }
    WEB = ("brave", "duckduckgo", "mojeek", "startpage", "yahoo")
    NO_MATCH_TEXTS = {
        "brave": "Not many great matches came back for your search",
        "duckduckgo": "No results found for <strong>zzqx</strong>",
        "mojeek": "No pages found matching: <b>zzqx</b>",
        "startpage": "Uh-oh, there are no results for this search.",
        "yahoo": "We did not find results for: <b>zzqx</b>. Check spelling or type a new query.",
    }
    ROBOT_CHECK = (200, "<html><body><p>Please complete the challenge to continue.</p></body></html>")
    # What Yahoo sends at times, for a query it has results for a moment later.
    OUT_OF_ORDER = (200, "<html><body><p>We had temporary problems searching for web pages.</p></body></html>")

    def __init__(self) -> None:
        self.requests: list[tuple[str, str, dict]] = []
        self.pages: dict[str, Page | Exception | Callable[[], Page]] = {name: self.refusal() for name in self.WEB}
        self.pages["wikipedia"] = (200, '["zzqx",[],[],[]]')
        self.pages["grokipedia"] = (200, '{"results":[],"searchTimeMs":60}')

    def request(self, _client: HttpClient, method: str, url: str, **kwargs: dict) -> SimpleNamespace:
        name = self.HOSTS[urlsplit(url).hostname]
        self.requests.append((name, url, kwargs))
        page = self.pages[name]
        if isinstance(page, Exception):
            raise page
        status, text = page() if callable(page) else page
        return SimpleNamespace(status_code=status, text=text)

    def asked(self) -> set[str]:
        return {name for name, _, _ in self.requests}

    @staticmethod
    def refusal(status: int = 403) -> Page:
        return status, "<html><body>Forbidden</body></html>"

    @staticmethod
    def results(*links: str) -> Page:
        """A page with each row in the markup of all five engines; a reader sees only its own."""
        rows = "".join(
            f"""
            <div data-type="web"><a href="{link}"><div class="title">Title {number}</div></a>
              <div class="snippet"><div class="content">Body {number}</div></div></div>
            <div class="result__body"><h2>Title {number}</h2><a href="{link}">Body {number}</a></div>
            <ul class="results"><li><h2><a href="{link}">Title {number}</a></h2><p class="s">Body {number}</p></li></ul>
            <div class="result css-1"><a href="{link}"><h2>Title {number}</h2></a><p>Body {number}</p></div>
            <div class="dd algo algo-sr relsrch">
              <div class="compTitle"><a href="{link}"><h3>Title {number}</h3></a></div>
              <div class="compText"><p>Body {number}</p></div></div>
            """
            for number, link in enumerate(links, start=1)
        )
        return 200, f"<html><body>{rows}</body></html>"

    @classmethod
    def no_match(cls, name: str) -> Page:
        return 200, f"<html><body><div><h1>{cls.NO_MATCH_TEXTS[name]}</h1></div></body></html>"


@pytest.fixture
def engines(monkeypatch):
    """The DuckDuckGo service, with ddgs's own readers on faked sites."""
    fake = FakeEngines()
    monkeypatch.setattr(HttpClient, "request", lambda client, *args, **kwargs: fake.request(client, *args, **kwargs))
    with patch("automation.agent.middlewares.web_search.site_settings") as settings:
        settings.web_search_engine = "duckduckgo"
        settings.web_search_max_results = 5
        yield fake


NO_ANSWER = "error: Web search failed. The search service gave no answer."


def outcome_lines(caplog) -> list[str]:
    return [record.getMessage() for record in caplog.records if record.getMessage().startswith("[web_search]")]


@pytest.fixture
def searxng():
    with patch("automation.agent.middlewares.web_search.site_settings") as settings:
        settings.web_search_engine = "searxng"
        settings.web_search_searxng_url = "http://searxng:8080/prefix/search"
        settings.web_search_searxng_timeout_seconds = 15
        settings.web_search_max_results = 2
        yield settings


class TestSearXNGSearch:
    async def test_invalid_environment_coercion_is_sanitized(self, searxng, httpx_mock):
        with (
            patch.object(
                type(searxng),
                "web_search_searxng_timeout_seconds",
                new_callable=PropertyMock,
                side_effect=ValueError("raw env secret"),
                create=True,
            ),
            pytest.raises(WebSearchConfigurationError, match="Invalid SearXNG configuration") as error,
        ):
            await web_search_tool.ainvoke({"query": "q"})

        assert "secret" not in str(error.value)
        assert httpx_mock.get_requests() == []

    async def test_dispatch_request_normalization_and_limit(self, searxng, httpx_mock):
        httpx_mock.add_response(
            json={
                "results": [
                    {"title": "Öffentliche API", "url": "https://example.org/a", "content": "Änderung"},
                    {"title": "Second", "url": "https://example.org/b", "content": None},
                    {"title": "Third", "url": "https://example.org/c", "content": "unused"},
                ]
            }
        )

        result = json.loads(await web_search_tool.ainvoke({"query": "a & b/ä? !docs"}))

        assert result == [
            {"title": "Öffentliche API", "link": "https://example.org/a", "content": "Änderung"},
            {"title": "Second", "link": "https://example.org/b", "content": ""},
        ]
        request = httpx_mock.get_request()
        assert request.method == "GET"
        assert request.url.scheme == "http"
        assert request.url.host == "searxng"
        assert request.url.port == 8080
        assert request.url.path == "/prefix/search"
        assert dict(request.url.params) == {"q": "a & b/ä? !docs", "format": "json"}
        assert request.headers["accept-language"] == "en"
        assert "authorization" not in request.headers

    async def test_docker_hostname_with_underscore_is_preserved(self, searxng, httpx_mock):
        searxng.web_search_searxng_url = "http://my_searxng:8080/prefix/search"
        httpx_mock.add_response(json={"results": []})

        assert json.loads(await web_search_tool.ainvoke({"query": "q"})) == []
        assert httpx_mock.get_request().url.host == "my_searxng"

    @pytest.mark.parametrize(
        "url",
        [
            "",
            "ftp://example.org/search",
            "http://user:secret@example.org/search",
            "http://example.org/search?secret=key",
            "http://example.org/search#fragment",
        ],
    )
    async def test_invalid_configuration_never_sends_request(self, searxng, httpx_mock, url):
        searxng.web_search_searxng_url = url

        with pytest.raises(WebSearchConfigurationError, match="SearXNG search URL") as error:
            await web_search_tool.ainvoke({"query": "q"})

        assert "secret" not in str(error.value)
        assert httpx_mock.get_requests() == []

    @pytest.mark.parametrize("timeout", [0, -1, 121])
    async def test_invalid_timeout_never_sends_request(self, searxng, httpx_mock, timeout):
        searxng.web_search_searxng_timeout_seconds = timeout

        with pytest.raises(WebSearchConfigurationError, match="between 1 and 120"):
            await web_search_tool.ainvoke({"query": "q"})

        assert httpx_mock.get_requests() == []

    @pytest.mark.parametrize("maximum", [0, -1])
    async def test_invalid_result_limit_never_sends_request(self, searxng, httpx_mock, maximum):
        searxng.web_search_max_results = maximum

        with pytest.raises(WebSearchConfigurationError, match="positive integer"):
            await web_search_tool.ainvoke({"query": "q"})

        assert httpx_mock.get_requests() == []

    @pytest.mark.parametrize("timeout", [1, 120])
    async def test_configured_timeout_is_sent(self, searxng, httpx_mock, timeout):
        searxng.web_search_searxng_url = "https://search.example.org/search"
        searxng.web_search_searxng_timeout_seconds = timeout
        httpx_mock.add_response(json={"results": []})
        assert json.loads(await web_search_tool.ainvoke({"query": "q"})) == []
        assert all(value == timeout for value in httpx_mock.get_request().extensions["timeout"].values())

    @pytest.mark.parametrize(
        "status, expected",
        [(401, "authentication"), (403, "Enable JSON"), (429, "rate limit"), (500, "HTTP 500"), (503, "HTTP 503")],
    )
    async def test_http_errors_are_sanitized_tool_results(self, searxng, httpx_mock, caplog, status, expected):
        httpx_mock.add_response(
            status_code=status,
            text="upstream-secret-and-private-details",
            headers={"Set-Cookie": "session=header-secret"},
        )

        result = await web_search_tool.ainvoke({"query": "q"})

        assert result.startswith("error: Web search failed.")
        assert expected in result
        assert "upstream-secret" not in result + caplog.text
        assert "header-secret" not in result + caplog.text
        assert "http://searxng" not in result + caplog.text
        record = next(record for record in caplog.records if "SearXNG web search failed" in record.getMessage())
        assert record.levelname == "ERROR"
        assert record.exc_info is None
        assert "HTTPStatusError" in record.getMessage()
        assert f"HTTP status={status}" in record.getMessage()

    async def test_redirect_is_not_followed(self, searxng, httpx_mock, caplog):
        httpx_mock.add_response(status_code=302, headers={"Location": "https://private.example.org/?secret=token"})

        result = await web_search_tool.ainvoke({"query": "!external query"})

        assert "redirects are not followed" in result
        assert "private.example" not in result
        assert "secret" not in result
        assert "secret" not in caplog.text
        assert len(httpx_mock.get_requests()) == 1

    @pytest.mark.parametrize(
        "error_type, detail, expected",
        [
            (httpx.ReadTimeout, "Read timed out while waiting for search", "timed out"),
            (httpx.ConnectError, "DNS lookup failed for search.internal", "network access"),
            (httpx.ConnectError, "Connection refused by search.internal:8080", "network access"),
            (httpx.ConnectError, "CERTIFICATE_VERIFY_FAILED: unknown issuer", "network access"),
        ],
    )
    async def test_transport_evidence_is_logged_but_not_returned(
        self, searxng, httpx_mock, caplog, error_type, detail, expected
    ):
        error = error_type(detail)
        httpx_mock.add_exception(error)

        result = await web_search_tool.ainvoke({"query": "q"})

        assert expected in result
        assert detail not in result
        assert detail in caplog.text
        record = next(record for record in caplog.records if "SearXNG web search failed" in record.getMessage())
        assert record.levelname == "ERROR"
        assert record.exc_info is not None
        assert record.exc_info[0] is error_type
        assert record.exc_info[1] is error
        assert record.exc_info[2] is not None

    async def test_ca_bundle_error_is_logged_but_not_returned(self, searxng, monkeypatch, caplog):
        def fail_client(**kwargs):
            raise FileNotFoundError("CA bundle /etc/search/ca.pem does not exist")

        monkeypatch.setattr("automation.agent.middlewares.web_search.httpx.AsyncClient", fail_client)

        result = await web_search_tool.ainvoke({"query": "q"})

        assert "transport configuration failed" in result
        assert "/etc/search/ca.pem" not in result
        assert "FileNotFoundError" in caplog.text
        assert "/etc/search/ca.pem" in caplog.text

    async def test_transport_setup_error_is_sanitized(self, searxng, monkeypatch, caplog):
        def fail_client(**kwargs):
            raise ValueError("proxy secret")

        monkeypatch.setattr("automation.agent.middlewares.web_search.httpx.AsyncClient", fail_client)

        result = await web_search_tool.ainvoke({"query": "q"})

        assert "transport configuration failed" in result
        assert "secret" not in result + caplog.text

    async def test_non_json_is_a_backend_failure(self, searxng, httpx_mock):
        httpx_mock.add_response(text="<html>secret sign-in page</html>")

        result = await web_search_tool.ainvoke({"query": "q"})

        assert "invalid JSON" in result
        assert "secret" not in result

    @pytest.mark.parametrize(
        "payload",
        [{}, [], {"results": None}, {"results": {}}, {"results": [], "unresponsive_engines": "private error"}],
    )
    async def test_invalid_payload_is_a_backend_failure(self, searxng, httpx_mock, payload):
        httpx_mock.add_response(json=payload)

        result = await web_search_tool.ainvoke({"query": "q"})

        assert "invalid search response" in result
        assert "private error" not in result

    async def test_empty_success_is_not_an_error(self, searxng, httpx_mock):
        httpx_mock.add_response(json={"results": [], "unresponsive_engines": []})

        assert json.loads(await web_search_tool.ainvoke({"query": "q"})) == []

    async def test_no_results_with_failed_engines_is_an_error(self, searxng, httpx_mock, caplog):
        httpx_mock.add_response(json={"results": [], "unresponsive_engines": [["private-engine", "secret"]]})

        result = await web_search_tool.ainvoke({"query": "q"})

        assert "engine failures" in result
        assert "secret" not in result + caplog.text
        assert "private-engine" not in result
        assert "private-engine" in caplog.text

    async def test_partial_results_remain_usable_and_flagged(self, searxng, httpx_mock, caplog):
        httpx_mock.add_response(
            json={
                "results": [{"title": "Result", "url": "https://example.org", "content": "snippet"}],
                "unresponsive_engines": [["google", "CAPTCHA"], ["brave", "too many requests"]],
            }
        )

        result = json.loads(await web_search_tool.ainvoke({"query": "q"}))

        assert result[0]["title"] == "Result"
        assert result[0]["link"] == "https://example.org"
        assert "Partial search results" in result[0]["content"]
        assert result[0]["content"].endswith("snippet")
        assert "google" not in json.dumps(result)
        assert "CAPTCHA" not in json.dumps(result)
        assert "google" in caplog.text
        assert "brave" in caplog.text
        assert any(record.levelname == "WARNING" for record in caplog.records)
        assert not any(record.levelname == "ERROR" for record in caplog.records)

    async def test_full_results_ignore_routine_engine_failures(self, searxng, httpx_mock, caplog):
        httpx_mock.add_response(
            json={
                "results": [
                    {"title": "First", "url": "https://example.org/first", "content": "first snippet"},
                    {"title": "Second", "url": "https://example.org/second", "content": "second snippet"},
                ],
                "unresponsive_engines": [["google", "CAPTCHA"]],
            }
        )

        result = json.loads(await web_search_tool.ainvoke({"query": "q"}))

        assert [row["content"] for row in result] == ["first snippet", "second snippet"]
        assert not any(record.levelname in {"WARNING", "ERROR"} for record in caplog.records)

    async def test_unusable_rows_are_skipped_before_limiting(self, searxng, httpx_mock):
        httpx_mock.add_response(
            json={
                "results": [
                    None,
                    {"url": "file:///etc/passwd"},
                    {"url": "https://user:secret@example.org"},
                    {"url": "https://example.org/first", "title": None},
                    {"url": "https://example.org/second", "content": "second"},
                    {"url": "https://example.org/third"},
                ]
            }
        )

        result = json.loads(await web_search_tool.ainvoke({"query": "q"}))

        assert [row["link"] for row in result] == ["https://example.org/first", "https://example.org/second"]
        assert result[0]["title"] == "https://example.org/first"
        assert result[0]["content"] == ""
        assert "secret" not in json.dumps(result)

    async def test_fewer_valid_results_are_flagged_after_skipping_unusable_rows(self, searxng, httpx_mock, caplog):
        httpx_mock.add_response(json={"results": [{"url": "file:///etc/passwd"}, {"url": "https://example.org"}]})

        result = json.loads(await web_search_tool.ainvoke({"query": "q"}))

        assert len(result) == 1
        assert "Partial search results" in result[0]["content"]
        assert any(record.levelname == "WARNING" for record in caplog.records)

    async def test_only_unusable_rows_are_a_backend_failure(self, searxng, httpx_mock):
        httpx_mock.add_response(json={"results": [{"title": "Not a citable result"}]})

        result = await web_search_tool.ainvoke({"query": "q"})

        assert "no usable result entries" in result


class TestDuckDuckGoSearch:
    async def test_link_that_is_no_web_address_is_left_out(self, engines):
        engines.pages["brave"] = engines.results("/go/v1/abc", "https://example.com")

        result = json.loads(await web_search_tool.ainvoke({"query": "q"}))

        assert result == [{"title": "Title 2", "link": "https://example.com", "content": "Body 2"}]

    @pytest.mark.parametrize("link", ["/go/v1/abc", "/go/v1#abc", "https://search.brave.com/go/v1/abc"])
    async def test_engine_with_only_dead_links_has_failed(self, engines, caplog, link):
        engines.pages["brave"] = engines.results(link, link + "d")

        with caplog.at_level("INFO", logger="daiv.tools"):
            result = await web_search_tool.ainvoke({"query": "q"})

        assert result == NO_ANSWER
        assert outcome_lines(caplog) == ["[web_search] Tool result (outcome=failed, results=0, service=duckduckgo)"]

    async def test_redirect_gives_the_address_it_holds(self, engines):
        target = "https://example.com/my%20file.pdf?a=1&b=2"
        engines.pages["duckduckgo"] = engines.results(
            f"//duckduckgo.com/l/?uddg={quote(target, safe='')}&amp;rut=abc", "//duckduckgo.com/l/?rut=abc"
        )

        result = json.loads(await web_search_tool.ainvoke({"query": "q"}))

        assert [row["link"] for row in result] == [target]

    @pytest.mark.parametrize(
        "name, ad",
        [
            ("duckduckgo", "//duckduckgo.com/y.js?ad_domain=shop.example"),
            ("duckduckgo", f"//duckduckgo.com/l/?uddg={quote('https://duckduckgo.com/y.js?ad_domain=x', safe='')}"),
            ("yahoo", f"https://r.search.yahoo.com/RU={quote('https://www.bing.com/aclick?ld=x', safe='')}/RK=0"),
        ],
    )
    async def test_ad_is_left_out(self, engines, name, ad):
        engines.pages[name] = engines.results(ad, "https://example.com")

        result = json.loads(await web_search_tool.ainvoke({"query": "q"}))

        assert [row["link"] for row in result] == ["https://example.com"]

    async def test_emoji_domain_is_a_link(self, engines):
        engines.pages["mojeek"] = engines.results("https://xn--ls8h.la/x", "https://example.com")

        result = json.loads(await web_search_tool.ainvoke({"query": "q"}))

        assert [row["link"] for row in result] == ["https://xn--ls8h.la/x", "https://example.com"]

    async def test_yahoo_redirect_gives_the_address_it_holds(self, engines):
        target = "https://example.com/my%20file.pdf?a=1&b=2"
        engines.pages["yahoo"] = engines.results(
            f"https://r.search.yahoo.com/_ylt=x/RV=2/RU={quote(target, safe='')}/RK=0/RS=y",
            "https://r.search.yahoo.com/_ylt=x/RV=2/RK=0/RS=y",
        )

        result = json.loads(await web_search_tool.ainvoke({"query": "q"}))

        assert [row["link"] for row in result] == [target]

    async def test_yahoo_phone_page_is_read(self, engines):
        # ddgs asks as a random device, and Yahoo sends phones another page, with its rows nested.
        engines.pages["yahoo"] = (
            200,
            """<html><body><section class="dd algo s-algo algo-sr Sr"><div class="compTitle"><h3>
            <a href="https://example.com/1" aria-label="First"><span>example.com</span>First</a></h3></div>
            <div class="compText"><p>One</p></div><section class="dd algo s-algo algo-sr Sr"><div class="compTitle">
            <h3><a href="https://example.com/2" aria-label="Second"><span>example.com</span>Second</a></h3></div>
            <div class="compText"><p>Two</p></div></section></section></body></html>""",
        )

        result = json.loads(await web_search_tool.ainvoke({"query": "q"}))

        assert result == [
            {"title": "First", "link": "https://example.com/1", "content": "One"},
            {"title": "Second", "link": "https://example.com/2", "content": "Two"},
        ]

    @pytest.mark.parametrize("name", FakeEngines.WEB)
    async def test_one_engine_without_a_match_means_nothing_found(self, engines, caplog, name):
        engines.pages[name] = engines.no_match(name)

        with caplog.at_level("INFO", logger="daiv.tools"):
            result = await web_search_tool.ainvoke({"query": "q"})

        assert json.loads(result) == []
        assert outcome_lines(caplog) == [
            "[web_search] Tool result (outcome=nothing_found, results=0, service=duckduckgo)"
        ]

    async def test_duckduckgo_page_without_a_match_is_nothing_found(self, engines):
        # Its message sits where a result does, so ddgs reads a result without a link.
        engines.pages["duckduckgo"] = (
            200,
            """<html><body><div class="result result--no-result"><div class="links_main links_deep result__body">
            <div class="no-results__message"><h1>No results found for <strong>zzqx</strong></h1></div></div></div>
            </body></html>""",
        )

        assert json.loads(await web_search_tool.ainvoke({"query": "q"})) == []

    async def test_reference_works_without_an_entry_do_not_count_as_an_answer(self, engines, caplog):
        with caplog.at_level("INFO", logger="daiv.tools"):
            result = await web_search_tool.ainvoke({"query": "q"})

        assert {"wikipedia", "grokipedia"} <= engines.asked()
        assert result == NO_ANSWER
        assert outcome_lines(caplog) == ["[web_search] Tool result (outcome=failed, results=0, service=duckduckgo)"]

    async def test_entry_of_a_reference_work_alone_is_flagged_as_partial(self, engines, caplog):
        engines.pages["grokipedia"] = (200, '{"results":[{"title":"Zzqx","slug":"zzqx","snippet":"An entry"}]}')

        result = json.loads(await web_search_tool.ainvoke({"query": "q"}))

        assert [row["link"] for row in result] == ["https://grokipedia.com/page/zzqx"]
        assert result[0]["content"].startswith("[Partial search results:")
        assert result[0]["content"].endswith("An entry")
        record = next(record for record in caplog.records if record.levelname == "ERROR")
        assert "yahoo: HTTP 403" in record.getMessage()

    async def test_entry_of_a_reference_work_is_not_partial_when_a_web_engine_answered(self, engines, caplog):
        engines.pages["grokipedia"] = (200, '{"results":[{"title":"Zzqx","slug":"zzqx","snippet":"An entry"}]}')
        engines.pages["mojeek"] = engines.no_match("mojeek")

        result = json.loads(await web_search_tool.ainvoke({"query": "q"}))

        assert [row["content"] for row in result] == ["An entry"]
        assert not any(record.levelname == "ERROR" for record in caplog.records)

    @pytest.mark.parametrize("page", [FakeEngines.ROBOT_CHECK, FakeEngines.OUT_OF_ORDER])
    async def test_page_without_results_or_no_match_text_is_a_failure(self, engines, page):
        engines.pages |= dict.fromkeys(engines.WEB, page)

        assert await web_search_tool.ainvoke({"query": "q"}) == NO_ANSWER

    async def test_no_match_text_in_a_script_is_not_an_answer(self, engines):
        script = "<script>messages = {none: 'there are no results for this search'}</script>"
        engines.pages["startpage"] = (200, f"<html><body>{script}<p>Verifying your request</p></body></html>")

        assert await web_search_tool.ainvoke({"query": "q"}) == NO_ANSWER

    @pytest.mark.parametrize("status", [202, 403, 429])
    async def test_refusals_are_a_failure(self, engines, status):
        engines.pages |= dict.fromkeys(engines.WEB, engines.refusal(status))

        assert await web_search_tool.ainvoke({"query": "q"}) == NO_ANSWER

    async def test_results_survive_an_engine_that_times_out(self, engines, caplog):
        links = [f"https://example.com/{number}" for number in range(5)]
        engines.pages |= dict.fromkeys(engines.WEB, TimeoutException("operation timed out"))
        engines.pages["brave"] = engines.results(*links)

        with caplog.at_level("INFO", logger="daiv.tools"):
            result = json.loads(await web_search_tool.ainvoke({"query": "q"}))

        assert [row["link"] for row in result] == links
        assert outcome_lines(caplog) == ["[web_search] Tool result (outcome=results, results=5, service=duckduckgo)"]
        assert not any(record.levelname == "ERROR" for record in caplog.records)

    async def test_no_more_engines_are_asked_than_the_results_need(self, engines):
        links = [f"https://example.com/{number}" for number in range(7)]
        engines.pages |= dict.fromkeys(engines.WEB, engines.results(*links))

        result = json.loads(await web_search_tool.ainvoke({"query": "q"}))

        assert [row["link"] for row in result] == links[:5]
        assert len(engines.asked() & set(engines.WEB)) == 2

    @pytest.mark.parametrize("name", FakeEngines.WEB)
    async def test_each_engine_gives_its_results(self, engines, name):
        engines.pages[name] = engines.results("https://example.com/1", "https://example.com/2")

        result = json.loads(await web_search_tool.ainvoke({"query": "q"}))

        assert result == [
            {"title": "Title 1", "link": "https://example.com/1", "content": "Body 1"},
            {"title": "Title 2", "link": "https://example.com/2", "content": "Body 2"},
        ]

    async def test_pages_of_any_age_are_searched(self, engines):
        await web_search_tool.ainvoke({"query": "q"})

        assert engines.asked() == set(ENGINES["text"])
        age_limits = {"tf", "df", "with_date", "btf"}
        for _, _, sent in engines.requests:
            assert not age_limits & ((sent.get("params") or {}) | (sent.get("data") or {})).keys()

    async def test_other_work_goes_on_while_a_search_waits(self, engines):
        waiting, answered = threading.Event(), threading.Event()
        answered_in_time = []

        def slow_page() -> Page:
            waiting.set()
            answered_in_time.append(answered.wait(timeout=2))
            return engines.results("https://example.com")

        async def second_request() -> None:
            while not waiting.is_set():
                await asyncio.sleep(0.01)
            answered.set()

        engines.pages["brave"] = slow_page
        await asyncio.gather(web_search_tool.ainvoke({"query": "q"}), second_request())

        assert answered_in_time == [True]

    async def test_error_text_of_an_engine_stays_out_of_the_result(self, engines, caplog):
        address = "https://search.example.com/search?q=private"
        engines.pages |= dict.fromkeys(engines.pages, DDGSException(f"ConnectError: dns error for {address}"))

        result = await web_search_tool.ainvoke({"query": "q"})

        assert result == NO_ANSWER
        assert address in caplog.text

    async def test_failed_search_is_logged_with_its_evidence(self, engines, caplog):
        # Sentry records ERROR and above only, so a warning would hide a service that is always down.
        engines.pages["mojeek"] = engines.ROBOT_CHECK

        await web_search_tool.ainvoke({"query": "test query"})

        record = next(record for record in caplog.records if "Web search failed" in record.getMessage())
        assert record.levelname == "ERROR"
        assert "'test query'" in record.getMessage()
        assert "brave: HTTP 403" in caplog.text
        assert "mojeek: a page with neither results nor" in caplog.text

    async def test_engines_that_failed_are_named_when_others_answered(self, engines, caplog):
        engines.pages["brave"] = engines.no_match("brave")

        await web_search_tool.ainvoke({"query": "q"})

        record = next(record for record in caplog.records if record.levelname == "WARNING")
        assert "yahoo: HTTP 403" in record.getMessage()
        assert "brave" not in record.getMessage()

    async def test_failed_search_sends_nothing_to_a_configured_tavily(self, engines, httpx_mock, caplog):
        with (
            patch("automation.agent.middlewares.web_search.site_settings") as settings,
            patch("automation.agent.middlewares.web_search.TavilySearchAPIWrapper") as tavily,
        ):
            settings.web_search_engine = "duckduckgo"
            settings.web_search_max_results = 5
            settings.web_search_api_key = SecretStr("key")

            with caplog.at_level("INFO", logger="daiv.tools"):
                result = await web_search_tool.ainvoke({"query": "q"})

        assert result == NO_ANSWER
        assert outcome_lines(caplog) == ["[web_search] Tool result (outcome=failed, results=0, service=duckduckgo)"]
        tavily.assert_not_called()
        assert httpx_mock.get_requests() == []

    async def test_special_characters_survive(self, engines):
        engines.pages["brave"] = (
            200,
            """<html><body><div data-type="web"><a href="https://example.com/q?a=1&amp;b=2">
            <div class="title">Why &quot;X&quot; beats Y &amp; Ü</div></a></div></body></html>""",
        )

        result = await web_search_tool.ainvoke({"query": "q"})

        assert json.loads(result)[0]["title"] == 'Why "X" beats Y & Ü'
        assert json.loads(result)[0]["link"] == "https://example.com/q?a=1&b=2"
        assert "Ü" in result


@pytest.fixture
def tavily():
    with (
        patch("automation.agent.middlewares.web_search.site_settings") as settings,
        patch("automation.agent.middlewares.web_search.TavilySearchAPIWrapper") as wrapper_class,
    ):
        settings.web_search_engine = "tavily"
        settings.web_search_max_results = 5
        settings.web_search_api_key = SecretStr("key")
        wrapper_class.return_value.raw_results_async = AsyncMock(return_value={"answer": None, "results": []})
        yield wrapper_class.return_value.raw_results_async


class TestTavilySearch:
    async def test_suggested_answer_comes_first(self, tavily):
        tavily.return_value = {
            "answer": "Test tavily answer",
            "results": [{"content": "Test tavily content", "title": "Test tavily title", "url": "https://example.com"}],
        }

        result = json.loads(await web_search_tool.ainvoke({"query": "test query"}))

        # link="" lets the model tell Tavily's own answer from the results it can cite.
        assert result == [
            {"title": "Suggested answer", "link": "", "content": "Test tavily answer"},
            {"title": "Test tavily title", "link": "https://example.com", "content": "Test tavily content"},
        ]
        tavily.assert_called_once_with("test query", max_results=5, include_answer=True)

    async def test_no_results(self, tavily):
        assert json.loads(await web_search_tool.ainvoke({"query": "test query"})) == []

    async def test_link_that_is_no_web_address_is_left_out(self, tavily):
        tavily.return_value["results"] = [
            {"content": "", "title": "Relative", "url": "/page"},
            {"content": "", "title": "Whole", "url": "https://example.com"},
        ]

        result = json.loads(await web_search_tool.ainvoke({"query": "q"}))

        assert [row["title"] for row in result] == ["Whole"]

    async def test_only_links_that_are_no_web_address_are_a_failure(self, tavily):
        tavily.return_value["results"] = [{"content": "", "title": "Relative", "url": "/page"}]

        assert await web_search_tool.ainvoke({"query": "q"}) == NO_ANSWER

    async def test_failure_stays_out_of_the_result(self, tavily, caplog):
        # TavilySearchAPIWrapper flattens every non-200 into a bare Exception.
        tavily.side_effect = Exception("Error 503: Service Unavailable")

        result = await web_search_tool.ainvoke({"query": "test query"})

        assert result == NO_ANSWER
        assert "Error 503: Service Unavailable" in caplog.text

    @pytest.mark.parametrize("api_key", [None, SecretStr("")])
    @patch("automation.agent.middlewares.web_search.site_settings")
    async def test_unusable_api_key_propagates(self, mock_settings, api_key):
        mock_settings.web_search_engine = "tavily"
        mock_settings.web_search_api_key = api_key

        with pytest.raises(WebSearchConfigurationError, match="Web search API key is not configured"):
            await web_search_tool.ainvoke({"query": "test query"})


class TestWebSearchOutcome:
    @patch("automation.agent.middlewares.web_search.site_settings")
    async def test_invalid_search_service_fails_the_run(self, mock_settings):
        mock_settings.web_search_engine = "invalid_engine"

        with pytest.raises(WebSearchConfigurationError, match="Invalid web search engine: invalid_engine"):
            await web_search_tool.ainvoke({"query": "test query"})

    async def test_results_are_counted(self, engines, caplog):
        engines.pages["brave"] = engines.results("https://example.com/1", "/go/v1/abc", "https://example.com/2")

        with caplog.at_level("INFO", logger="daiv.tools"):
            await web_search_tool.ainvoke({"query": "q"})

        assert outcome_lines(caplog) == ["[web_search] Tool result (outcome=results, results=2, service=duckduckgo)"]

    async def test_suggested_answer_alone_counts_no_result(self, tavily, caplog):
        tavily.return_value["answer"] = "Test tavily answer"

        with caplog.at_level("INFO", logger="daiv.tools"):
            await web_search_tool.ainvoke({"query": "q"})

        assert outcome_lines(caplog) == ["[web_search] Tool result (outcome=results, results=0, service=tavily)"]

    @pytest.mark.parametrize("failed_engines, outcome", [([["google", "CAPTCHA"]], "failed"), ([], "nothing_found")])
    async def test_searxng_outcome(self, searxng, httpx_mock, caplog, failed_engines, outcome):
        httpx_mock.add_response(json={"results": [], "unresponsive_engines": failed_engines})

        with caplog.at_level("INFO", logger="daiv.tools"):
            await web_search_tool.ainvoke({"query": "q"})

        assert outcome_lines(caplog) == [f"[web_search] Tool result (outcome={outcome}, results=0, service=searxng)"]


class TestWebSearchMiddleware:
    @patch("automation.agent.middlewares.web_search.timezone")
    async def test_system_prompt_contains_current_year(self, mock_timezone):
        mock_timezone.localdate.return_value = date(2026, 3, 14)

        middleware = WebSearchMiddleware()
        request = MagicMock()
        request.system_prompt = "Base prompt"
        request.override.return_value = request
        handler = AsyncMock()

        await middleware.awrap_model_call(request, handler)

        call_kwargs = request.override.call_args
        system_prompt = call_kwargs.kwargs["system_prompt"]
        assert "2026" in system_prompt
        assert "2025" in system_prompt  # previous year in the "NOT" example
        assert "2024" not in system_prompt

    @patch("automation.agent.middlewares.web_search.timezone")
    async def test_system_prompt_does_not_contain_hardcoded_year(self, mock_timezone):
        mock_timezone.localdate.return_value = date(2030, 1, 1)

        middleware = WebSearchMiddleware()
        request = MagicMock()
        request.system_prompt = "Base prompt"
        request.override.return_value = request
        handler = AsyncMock()

        await middleware.awrap_model_call(request, handler)

        call_kwargs = request.override.call_args
        system_prompt = call_kwargs.kwargs["system_prompt"]
        assert "2030" in system_prompt
        assert "2029" in system_prompt
        # Should not contain any other hardcoded years
        assert "2025" not in system_prompt
        assert "2026" not in system_prompt

    @patch("automation.agent.middlewares.web_search.timezone")
    async def test_system_prompt_appended_to_base_prompt(self, mock_timezone):
        mock_timezone.localdate.return_value = date(2026, 6, 15)

        middleware = WebSearchMiddleware()
        request = MagicMock()
        request.system_prompt = "Base prompt"
        request.override.return_value = request
        handler = AsyncMock()

        await middleware.awrap_model_call(request, handler)

        call_kwargs = request.override.call_args
        system_prompt = call_kwargs.kwargs["system_prompt"]
        assert system_prompt.startswith("Base prompt\n\n")
        assert "## Web Search tool" in system_prompt

    async def test_the_year_is_the_one_of_the_active_time_zone(self, monkeypatch):
        monkeypatch.setattr("django.utils.timezone.now", lambda: datetime(2026, 12, 31, 23, 30, tzinfo=UTC))
        request = MagicMock()
        request.system_prompt = "Base prompt"
        request.override.return_value = request

        with timezone.override(ZoneInfo("Europe/Berlin")):
            await WebSearchMiddleware().awrap_model_call(request, AsyncMock())

        assert "Use the current year (2027) in queries" in request.override.call_args.kwargs["system_prompt"]

    @patch("automation.agent.middlewares.web_search.timezone")
    async def test_handler_called_with_overridden_request(self, mock_timezone):
        mock_timezone.localdate.return_value = date(2026, 3, 14)

        middleware = WebSearchMiddleware()
        request = MagicMock()
        overridden_request = MagicMock()
        request.override.return_value = overridden_request
        handler = AsyncMock()

        await middleware.awrap_model_call(request, handler)

        handler.assert_awaited_once_with(overridden_request)


class TestWebSearchSystemPrompt:
    @pytest.fixture
    def prompt(self):
        return WEB_SEARCH_SYSTEM_PROMPT.format(current_year=2026, previous_year=2025)

    def test_states_year_rule(self, prompt):
        assert "Year in queries:" in prompt
        assert "Use the current year (2026) in queries" in prompt

    def test_states_sources_rule(self, prompt):
        assert "Sources:" in prompt
        assert (
            "List each result you used as `[<title>](<link>)`. "
            'Skip entries with an empty `link` (the "Suggested answer" hint).'
        ) in prompt

    @pytest.mark.parametrize("emphasis", ["MANDATORY", "CRITICAL REQUIREMENT", "You MUST"])
    def test_has_no_emphasis_markers(self, prompt, emphasis):
        assert emphasis not in prompt
