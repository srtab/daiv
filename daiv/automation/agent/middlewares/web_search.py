from __future__ import annotations

import asyncio
import json
import logging
import random
import re
from abc import ABC, abstractmethod
from functools import cached_property
from itertools import batched
from typing import TYPE_CHECKING, Annotated, Any, ClassVar, Self
from urllib.parse import quote

from django.core.exceptions import ValidationError
from django.utils import timezone

import httpx
from ddgs import DDGS
from ddgs.engines.brave import Brave
from ddgs.engines.duckduckgo import Duckduckgo
from ddgs.engines.grokipedia import Grokipedia
from ddgs.engines.mojeek import Mojeek
from ddgs.engines.startpage import Startpage
from ddgs.engines.wikipedia import Wikipedia
from ddgs.engines.yahoo import Yahoo
from ddgs.results import ResultsAggregator, TextResult
from ddgs.similarity import SimpleFilterRanker
from langchain.agents.middleware import AgentMiddleware, ModelRequest, ModelResponse
from langchain_community.utilities.tavily_search import TavilySearchAPIWrapper
from langchain_core.tools import tool

from automation.agent.sent_prompt import Fact
from core.models import WebSearchEngineChoices
from core.site_settings import site_settings
from core.validators import validate_searxng_url

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Mapping

    from ddgs.base import BaseSearchEngine

logger = logging.getLogger("daiv.tools")

WEB_SEARCH_NAME = "web_search"


class WebSearchConfigurationError(ValueError):
    """Operator misconfiguration of the web search engine (unrecognized engine value, missing API key).

    Raised past the tool's catch-all so a misconfiguration, which no rephrasing fixes, fails the
    run instead of degrading into a tool result nobody reads.
    """


class SearXNGSearchError(RuntimeError):
    """A sanitized SearXNG failure that is safe for the model and diagnostics."""

    def __init__(self, message: str, *, engine_names: tuple[str, ...] = (), http_status: int | None = None):
        super().__init__(message)
        self.engine_names = engine_names
        self.http_status = http_status


class SearchService(ABC):
    """What the site's web search setting names: one of DuckDuckGo, Tavily and SearXNG."""

    @classmethod
    @abstractmethod
    def from_settings(cls) -> Self:
        """Build the service from the site's settings."""

    @abstractmethod
    async def search(self, query: str) -> list[dict[str, str]]:
        """Return the results, none when the service has no match, and raise when it gave no answer."""

    @staticmethod
    def complete_link(href: str) -> str | None:
        """Return the address when it is a whole `http` or `https` one, which the agent can open."""
        try:
            url = httpx.URL(href)
        except httpx.InvalidURL:
            return None
        # `host` decodes an `xn--` name, and raises on one with an emoji.
        if url.scheme not in {"http", "https"} or not url.raw_host or url.userinfo:
            return None
        return str(url)

    @staticmethod
    def flag_partial(results: list[dict[str, str]], reason: str) -> None:
        """Tell the agent, in the first result, why the results are incomplete."""
        results[0]["content"] = f"[Partial search results: {reason}] {results[0]['content']}"


class SearXNGSearch(SearchService):
    """Own the configured SearXNG endpoint, transport and result normalization."""

    def __init__(self, *, url: str, timeout_seconds: int, max_results: int):
        if not isinstance(url, str) or not url:
            raise WebSearchConfigurationError(
                "SearXNG search URL is missing. Set DAIV_WEB_SEARCH_SEARXNG_URL or use the config UI."
            )
        try:
            validate_searxng_url(url)
        except ValidationError:
            raise WebSearchConfigurationError(
                "SearXNG search URL must be an HTTP(S) endpoint without credentials, query or fragment."
            ) from None
        if isinstance(timeout_seconds, bool) or not isinstance(timeout_seconds, int) or not 1 <= timeout_seconds <= 120:
            raise WebSearchConfigurationError("SearXNG search timeout must be an integer between 1 and 120 seconds.")
        if isinstance(max_results, bool) or not isinstance(max_results, int) or max_results < 1:
            raise WebSearchConfigurationError("Web search maximum results must be a positive integer.")
        self.url = url
        self.timeout_seconds = timeout_seconds
        self.max_results = max_results

    @classmethod
    def from_settings(cls) -> SearXNGSearch:
        try:
            url = site_settings.web_search_searxng_url
            timeout = site_settings.web_search_searxng_timeout_seconds
            maximum = site_settings.web_search_max_results
        except ValueError, TypeError:
            # Integer environment coercion includes its raw value in the exception.
            raise WebSearchConfigurationError(
                "Invalid SearXNG configuration. Check its URL, timeout and web search result limit."
            ) from None
        return cls(url=url, timeout_seconds=timeout, max_results=maximum)

    async def search(self, query: str) -> list[dict[str, str]]:
        try:
            return self._results(await self._payload(query))
        except SearXNGSearchError as exc:
            # Keep transport evidence operator-side while the model sees only the
            # sanitized message. HTTP failures never attach response bodies/headers.
            error_type = "HTTPStatusError" if exc.http_status else type(exc.__cause__ or exc).__name__
            logger.error(
                "SearXNG web search failed (%s): %s; HTTP status=%s; unavailable engines=%s.",
                error_type,
                exc,
                exc.http_status,
                exc.engine_names,
                exc_info=exc.__cause__,
            )
            raise

    async def _payload(self, query: str) -> object:
        try:
            # An external search bang can redirect to a result site. Keep requests
            # scoped to the operator's endpoint; never follow that redirect.
            async with httpx.AsyncClient(timeout=self.timeout_seconds, follow_redirects=False) as client:
                response = await client.get(
                    self.url, params={"q": query, "format": "json"}, headers={"Accept-Language": "en"}
                )
                response.raise_for_status()
        except httpx.TimeoutException as exc:
            raise SearXNGSearchError(
                "SearXNG request timed out. Check service health or the configured timeout."
            ) from exc
        except httpx.HTTPStatusError as exc:
            raise SearXNGSearchError(
                self._http_error(exc.response.status_code), http_status=exc.response.status_code
            ) from None
        except httpx.RequestError as exc:
            raise SearXNGSearchError(
                "SearXNG request failed. Check network access, proxy configuration and TLS trust."
            ) from exc
        except OSError as exc:
            raise SearXNGSearchError(
                "SearXNG transport configuration failed. Check the endpoint, proxy and CA bundle."
            ) from exc
        except ValueError, httpx.InvalidURL:
            raise SearXNGSearchError(
                "SearXNG transport configuration failed. Check the endpoint, proxy and CA bundle."
            ) from None
        try:
            return response.json()
        except ValueError:
            raise SearXNGSearchError(
                "SearXNG returned invalid JSON. Check JSON output and proxy configuration."
            ) from None

    def _http_error(self, status: int) -> str:
        if status == 403:
            return "SearXNG refused the request (HTTP 403). Enable JSON output and check access permissions."
        if status == 401:
            return "SearXNG authentication is required (HTTP 401). Check the search endpoint's access configuration."
        if status == 429:
            return "SearXNG rate limit reached (HTTP 429). Check the instance's limiter settings."
        if 300 <= status < 400:
            return "SearXNG redirected the request. Configure the final search endpoint; redirects are not followed."
        return f"SearXNG returned HTTP {status}. Check the search service and its proxy."

    def _results(self, payload: object) -> list[dict[str, str]]:
        if not isinstance(payload, dict) or not isinstance(payload.get("results"), list):
            raise SearXNGSearchError("SearXNG returned an invalid search response. Check the endpoint and JSON output.")
        engine_errors = payload.get("unresponsive_engines", [])
        if not isinstance(engine_errors, list):
            raise SearXNGSearchError("SearXNG returned an invalid search response. Check the endpoint and JSON output.")
        engine_names = tuple(
            error[0]
            for error in engine_errors
            if isinstance(error, list | tuple) and error and isinstance(error[0], str)
        )
        results = []
        invalid_results = False
        for result in payload["results"]:
            normalized = self._result(result)
            if normalized is None:
                invalid_results = True
                continue
            results.append(normalized)
            if len(results) >= self.max_results:
                break
        if not results and engine_errors:
            raise SearXNGSearchError(
                "SearXNG returned no usable results and reported engine failures. Check engine health.",
                engine_names=engine_names,
            )
        if not results and invalid_results:
            raise SearXNGSearchError("SearXNG returned no usable result entries. Check the endpoint's response format.")
        if results and len(results) < self.max_results and (engine_errors or invalid_results):
            logger.warning(
                "SearXNG returned fewer results than requested; unavailable engines=%s, invalid result entries=%s.",
                engine_names,
                invalid_results,
            )
            self.flag_partial(results, "some engines or result entries failed.")
        return results

    def _result(self, result: object) -> dict[str, str] | None:
        if not isinstance(result, dict) or not isinstance(result.get("url"), str):
            return None
        link = self.complete_link(result["url"])
        if link is None:
            return None
        title, content = result.get("title"), result.get("content")
        if title is not None and not isinstance(title, str) or content is not None and not isinstance(content, str):
            return None
        return {"title": title or link, "link": link, "content": content or ""}


class TavilySearch(SearchService):
    """Search with the Tavily API."""

    def __init__(self, *, api_key: str, max_results: int):
        self.api_key = api_key
        self.max_results = max_results

    @classmethod
    def from_settings(cls) -> Self:
        api_key = site_settings.web_search_api_key
        if not api_key:
            raise WebSearchConfigurationError(
                "Web search API key is not configured. Set DAIV_WEB_SEARCH_API_KEY or use the config UI."
            )
        return cls(api_key=api_key.get_secret_value(), max_results=site_settings.web_search_max_results)

    async def search(self, query: str) -> list[dict[str, str]]:
        payload = await TavilySearchAPIWrapper(tavily_api_key=self.api_key).raw_results_async(
            query, max_results=self.max_results, include_answer=True
        )
        results = [
            {"title": result["title"], "link": link, "content": result["content"]}
            for result in payload["results"]
            if (link := self.complete_link(result["url"]))
        ]
        if payload["answer"]:
            return [{"title": "Suggested answer", "link": "", "content": payload["answer"]}, *results]
        if payload["results"] and not results:
            raise RuntimeError("Tavily gave only results without a complete link.")
        return results


class EngineFailedError(RuntimeError):
    """One engine of the DuckDuckGo service gave no answer. The text is for operators, not the agent."""


class RawLinkResult(TextResult):
    """A result with its link as the page has it: ddgs decodes it, which breaks `my%20file.pdf`."""

    _normalizers: ClassVar[Mapping[str, Callable[[Any], str]]] = {**TextResult._normalizers, "href": str}


class WikipediaRawLink(Wikipedia):
    """Keep the entry's link as Wikipedia gives it: ddgs builds the result itself, and decodes it."""

    def extract_results(self, html_text: str) -> list[TextResult]:
        return [
            RawLinkResult(title=result.title, href=json.loads(html_text)[3][0], body=result.body)
            for result in super().extract_results(html_text)
        ]


class GrokipediaEncodedLink(Grokipedia):
    """Encode the entry's name in its link: ddgs doesn't, and `AC/DC` then leads to no page."""

    def extract_results(self, html_text: str) -> list[TextResult]:
        return [
            RawLinkResult(
                title=result.title,
                href=f"https://grokipedia.com/page/{quote(json.loads(html_text)['results'][0]['slug'], safe='')}",
                body=result.body,
            )
            for result in super().extract_results(html_text)
        ]


class YahooAnyLayout(Yahoo):
    """Read Yahoo's phone page too: ddgs asks as a random device but only reads the desktop page."""

    items_xpath = "//*[contains(concat(' ', @class, ' '), ' algo-sr ')]"
    elements_xpath: ClassVar[Mapping[str, str]] = {
        "title": "(.//a[h3])[1]/h3//text() | (.//h3//a)[1]/@aria-label",
        "href": "(.//a[h3] | .//h3//a)[1]/@href",
        "body": "(.//*[contains(@class, 'compText')])[1]//text()",
    }


class SearchEngine:
    """One engine that the DuckDuckGo service asks, through ddgs's reader for that engine's page.

    A reference work looks up one entry, so that finding none says nothing about the web: it has no
    `no_match_text`, which is what any other engine's page says when nothing matches.
    """

    # Redirects whose address doesn't hold their target, and ads: ddgs misses an ad in a redirect.
    _UNUSABLE_LINK = re.compile(
        r"https?://(search\.brave\.com/go/|rd?\.search\.yahoo\.com/|duckduckgo\.com/y\.js\?|www\.bing\.com/aclick\?)"
    )

    _TIMEOUT_SECONDS = 5

    def __init__(self, reader_class: type[BaseSearchEngine[Any]], *, no_match_text: str | None = None):
        self.name = reader_class.name
        # Whose index the engine searches; two engines can share one.
        self.provider = reader_class.provider
        self.is_reference_work = no_match_text is None
        self._reader_class = reader_class
        self._no_match_text = no_match_text

    @cached_property
    def _reader(self) -> BaseSearchEngine[Any]:
        reader_class = type(self._reader_class.__name__, (self._reader_class,), {"result_type": RawLinkResult})
        # `DDGS` is where ddgs reads an operator's `DDGS_PROXY`.
        return reader_class(proxy=DDGS()._proxy, timeout=self._TIMEOUT_SECONDS)

    def ask(self, query: str) -> list[TextResult]:
        """Return the results whose link opens, or none when the engine says that nothing matches."""
        try:
            return self._answer(self._page(query))
        except EngineFailedError:
            raise
        except Exception as exc:
            raise EngineFailedError(f"{self.name}: {type(exc).__name__}") from exc

    def _page(self, query: str) -> str:
        payload = self._reader.build_payload(query=query, region="us-en", safesearch="moderate", timelimit=None, page=1)
        response = self._reader.http_client.request(
            self._reader.search_method,
            self._reader.search_url,
            **{"params" if self._reader.search_method == "GET" else "data": payload},
        )
        if response.status_code != 200:
            raise EngineFailedError(f"{self.name}: HTTP {response.status_code}")
        return response.text

    def _answer(self, page: str) -> list[TextResult]:
        found = self._reader.post_extract_results(self._reader.extract_results(page))
        results = []
        for result in found:
            if link := self._open_link(result.href):
                result.href = link
                result.title = result.title or link
                results.append(result)
        if results or self.is_reference_work:
            return results
        if any(result.href for result in found):
            raise EngineFailedError(f"{self.name}: only links that do not open")
        # A robot check can come with HTTP 200 too.
        if not self._says_no_match(page):
            raise EngineFailedError(f"{self.name}: a page with neither results nor its 'no match' text")
        return []

    def _open_link(self, href: str) -> str | None:
        link = SearchService.complete_link(f"https:{href}" if href.startswith("//") else href)
        if link is None or self._UNUSABLE_LINK.match(link):
            return None
        url = httpx.URL(link)
        if url.raw_host == b"duckduckgo.com" and url.path == "/l/":
            return self._open_link(url.params.get("uddg", ""))
        return link

    def _says_no_match(self, page: str) -> bool:
        # A script can hold the text on any page, as one of the interface's messages.
        return bool(
            self._reader.extract_tree(page).xpath(
                "//*[not(self::script or self::style)]/text()[contains(., $text)]", text=self._no_match_text
            )
        )


class DuckDuckGoSearch(SearchService):
    """Ask several search engines, a few at a time, until they give enough results.

    The service has the name of one of its engines. They often refuse a server, so an engine that
    fails is told apart from one that has no match.
    """

    _ENGINES_AT_ONCE = 2

    def __init__(self, *, max_results: int):
        self.max_results = max_results

    @classmethod
    def from_settings(cls) -> Self:
        return cls(max_results=site_settings.web_search_max_results)

    async def search(self, query: str) -> list[dict[str, str]]:
        found: ResultsAggregator[TextResult] = ResultsAggregator({"href"})
        providers: set[str] = set()
        asked: list[SearchEngine] = []
        failures: dict[SearchEngine, EngineFailedError] = {}
        for batch in batched(self._engines(), self._ENGINES_AT_ONCE, strict=False):
            engines = [engine for engine in batch if engine.provider not in providers]
            answers = await asyncio.gather(*(self._ask(engine, query) for engine in engines))
            asked += engines
            for engine, answer in zip(engines, answers, strict=True):
                if isinstance(answer, EngineFailedError):
                    failures[engine] = answer
                elif answer:
                    found.extend(answer)
                    providers.add(engine.provider)
            if len(found) >= self.max_results:
                break
        web = [engine for engine in asked if not engine.is_reference_work]
        web_failed = bool(web) and all(engine in failures for engine in web)
        if web_failed and not len(found):
            raise ExceptionGroup("No search engine answered", list(failures.values()))
        if failures:
            logger.log(
                logging.ERROR if web_failed else logging.WARNING,
                "Search engines without an answer: %s",
                "; ".join(str(failure) for failure in failures.values()),
            )
        ranked = SimpleFilterRanker().rank(found.extract_dicts(), query)
        results = [
            {"title": result["title"], "link": result["href"], "content": result["body"]}
            for result in ranked[: self.max_results]
        ]
        if results and web_failed:
            self.flag_partial(results, "only encyclopedias answered, no web search engine did.")
        return results

    def _engines(self) -> list[SearchEngine]:
        web = [
            SearchEngine(Brave, no_match_text="Not many great matches came back for your search"),
            SearchEngine(Duckduckgo, no_match_text="No results found for"),
            SearchEngine(Mojeek, no_match_text="No pages found matching"),
            SearchEngine(Startpage, no_match_text="there are no results for this search"),
            SearchEngine(YahooAnyLayout, no_match_text="We did not find results for"),
        ]
        random.shuffle(web)
        return [SearchEngine(WikipediaRawLink), SearchEngine(GrokipediaEncodedLink), *web]

    async def _ask(self, engine: SearchEngine, query: str) -> list[TextResult] | EngineFailedError:
        try:
            return await asyncio.to_thread(engine.ask, query)
        except EngineFailedError as exc:
            return exc


class WebSearch:
    """Run one search through the service the site's setting names, and through no other."""

    _SERVICES: ClassVar[Mapping[str, type[SearchService]]] = {
        WebSearchEngineChoices.DUCKDUCKGO: DuckDuckGoSearch,
        WebSearchEngineChoices.TAVILY: TavilySearch,
        WebSearchEngineChoices.SEARXNG: SearXNGSearch,
    }

    def __init__(self, query: str):
        self.query = query
        self.service_name = site_settings.web_search_engine

    async def answer(self) -> str:
        """Return what the agent reads: the results as JSON, or `error:` and why there are none."""
        service = self._SERVICES.get(self.service_name)
        if service is None:
            raise WebSearchConfigurationError(f"Invalid web search engine: {self.service_name}")
        try:
            results = await service.from_settings().search(self.query)
        except WebSearchConfigurationError:
            raise
        except SearXNGSearchError as exc:
            reason = f"Details: {exc}"
        except Exception:
            # Returned, not raised: the ToolNode's default handler re-raises anything that is not a
            # ToolInvocationError, which aborts the whole run and discards every completed step.
            logger.exception("Web search failed for query %r", self.query)
            reason = "The search service gave no answer."
        else:
            count = sum(bool(row["link"]) for row in results)
            self._log_outcome("results" if results else "nothing_found", count=count)
            return json.dumps(results, ensure_ascii=False)
        self._log_outcome("failed")
        return f"error: Web search failed. {reason}"

    def _log_outcome(self, outcome: str, *, count: int = 0) -> None:
        logger.info("[web_search] Tool result (outcome=%s, results=%d, service=%s)", outcome, count, self.service_name)


WEB_SEARCH_TOOL_DESCRIPTION = f"""\
Search the web for up-to-date information and recent data, beyond your knowledge cutoff.

Usage examples:
  - Find programming language documentation and tutorials
  - Search for error solutions and debugging help
  - Get latest library versions and installation guides
  - Find code examples and implementation patterns

Examples:
  - Search documentation: `{WEB_SEARCH_NAME}(query="Python requests library documentation")`
  - Find solutions: `{WEB_SEARCH_NAME}(query="TypeError: 'NoneType' object is not callable")`
  - Get latest library versions: `{WEB_SEARCH_NAME}(query="Pandas latest version")`"""


WEB_SEARCH_SYSTEM_PROMPT = f"""\
## Web Search tool

Use the `{WEB_SEARCH_NAME}` tool (load it via `tool_search` if it is not loaded) to search the web and use the results \
to inform your responses.

Result format:
  - The tool returns a JSON array of objects with `title`, `link`, and `content` fields.
  - An empty array (`[]`) means no relevant results were found — broaden the query and retry, or tell the user no results exist.
  - A plain string starting with `error:` instead of JSON means the search backend itself failed — this is a tool failure, not a result. Do not rephrase and retry: continue without web results and say so in your answer.
  - Tavily may prepend a synthesized summary as the first entry with `title="Suggested answer"` and `link=""`. Treat it as a hint, not a citable source.

Year in queries:
  - Use the current year ({{current_year}}) in queries about recent information, documentation or events.
  - Example: If today is {{current_year}}-07-15 and the user asks for "latest React docs", search for "React documentation {{current_year}}", NOT "React documentation {{previous_year}}".

Sources:
  - When your answer comes mainly from search results, end it with a "Sources:" section.
  - List each result you used as `[<title>](<link>)`. Skip entries with an empty `link` (the "Suggested answer" hint).
  - Example format:

    [Your answer here]

    Sources:
    - [Source Title 1](https://example.com/1)
    - [Source Title 2](https://example.com/2)"""  # noqa: E501


@tool(WEB_SEARCH_NAME, description=WEB_SEARCH_TOOL_DESCRIPTION)
async def web_search_tool(query: Annotated[str, "The search query."]) -> str:
    """
    Tool to search the web and use the results to inform responses.
    """
    return await WebSearch(query).answer()


class WebSearchMiddleware(AgentMiddleware):
    """
    Middleware to add the web search tool to the agent.
    """

    def __init__(self) -> None:
        """
        Initialize the middleware.
        """
        self.tools = [web_search_tool]

    async def awrap_model_call(
        self, request: ModelRequest, handler: Callable[[ModelRequest], Awaitable[ModelResponse]]
    ) -> ModelResponse:
        """
        Update the system prompt with the web search system prompt.
        """
        current_year = timezone.localdate().year
        web_search_prompt = WEB_SEARCH_SYSTEM_PROMPT.format(current_year=current_year, previous_year=current_year - 1)
        request = request.override(system_prompt=request.system_prompt + "\n\n" + web_search_prompt)  # ty: ignore[unsupported-operator]
        return await handler(request)

    async def prompt_facts(self, request: ModelRequest) -> list[Fact]:
        year = str(timezone.localdate().year)
        return [Fact(key="search_year", value=year, statement=f"The current year for web search queries is {year}.")]
