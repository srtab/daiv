from __future__ import annotations

import asyncio
import codecs
import copy
import hashlib
import json
import logging
import re
import zlib
from collections import Counter
from functools import cached_property
from typing import TYPE_CHECKING, Annotated, Any, NamedTuple
from urllib.parse import unquote, urldefrag, urljoin, urlparse, urlunparse

from django.core.cache import cache

import filetype
import markdownify
from bs4 import BeautifulSoup, NavigableString, Tag
from langchain.agents.middleware import AgentMiddleware, ModelRequest, ModelResponse
from langchain_core.messages import HumanMessage, SystemMessage
from langchain_core.tools import tool

from automation.agent.base import get_model
from automation.agent.model_spec import canonical_model_spec
from automation.conf import settings as automation_env_settings
from core.site_settings import site_settings
from core.ssrf import BlockedAddressError, PublicOnlyRouting
from daiv import USER_AGENT

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Iterable, Iterator

    from bs4 import PageElement
    from httpx import Response
    from langchain_core.messages import BaseMessage
    from pydantic import SecretStr

logger = logging.getLogger("daiv.tools")

WEB_FETCH_NAME = "web_fetch"

# Tighter than the site-wide model timeout: the fallback model or the page's own text stands in for a failed model.
WEB_FETCH_MODEL_TIMEOUT_SECONDS = 60

_HEADING_TAGS = ("h1", "h2", "h3", "h4", "h5", "h6")
_LISTED_HEADING_TAGS = ("h1", "h2", "h3")
_MAX_LISTED_ANCHORS = 60
_MAX_UNANSWERED_CHARS = 10_000
# Together they stay under the 80,000 characters at which deepagents moves a result to a file, which an agent without
# file tools can't read.
_MAX_TEXT_CHARS = 70_000
_MAX_LISTED_ANCHORS_CHARS = 6_000
_SELF_LINK = re.compile(r"^#.+")
_AROUND_CONTENT_TAGS = frozenset({"head", "title", "noscript", "nav", "header", "footer", "aside"})
_AROUND_CONTENT_ROLES = frozenset({"navigation", "banner", "contentinfo", "complementary"})

# HTML isn't named: an API that has both then answers with a web page instead of its data.
_ACCEPT_MARKDOWN = "text/markdown, */*;q=0.9"
_ACCEPT_HTML = "text/html, */*;q=0.9"
_HTML_TYPES = frozenset({"text/html", "application/xhtml+xml"})
_MARKDOWN_TYPES = frozenset({"text/markdown", "text/x-markdown"})
_MARKDOWN_SUFFIXES = (".md", ".markdown")
_TEXT_TYPE = re.compile(r"text/|.+[/+](?:x-)?(?:json|xml|javascript|yaml|toml)$")

WEB_FETCH_TOOL_DESCRIPTION = """\
Fetch a web page or a text file from a specified URL.

- Takes a URL and a prompt as input
- For a web page: converts its main content to markdown and returns the answer of a small, fast model to the prompt; \
an empty prompt returns the page's text instead
- For a text file (source code, JSON, XML, a `.md` file...): returns its text unchanged, whatever the prompt
- Long text is read one part at a time: the result says which part it covers, and `start_index` reads any other part
- Cannot read PDFs, archives, images or other binary files

Usage notes:
  - The URL must be a fully-formed valid URL
  - HTTP URLs will be automatically upgraded to HTTPS
  - A `#fragment` naming a section of an HTML page or Markdown text \
(e.g. https://docs.example.com/releases/#breaking-changes) reads only that section; a page read in parts lists the \
sections it has
  - Fetching the same URL again within a few minutes reads a cached copy
  - This tool is read-only and does not modify any files
  - When a URL redirects to a different host, the tool will inform you and provide the redirect URL in a special format:
      <redirect_url>https://new-host.example/path</redirect_url>"""


WEB_FETCH_SYSTEM_PROMPT = f"""\
## Web Fetch tool `{WEB_FETCH_NAME}`

Use the `{WEB_FETCH_NAME}` tool (load it via `tool_search` if it is not loaded) to retrieve and analyze web content.

Usage notes:
 - Provide a fully-formed URL.
 - HTTP URLs will be upgraded to HTTPS.
 - For a web page, a small model answers the prompt; a text file, such as source code or JSON, comes back unchanged.
 - When the result covers only a part of the text, call `{WEB_FETCH_NAME}` again with `start_index` to read another.
 - If the URL redirects to a different host, the tool will return a redirect tag:
   `<redirect_url>...</redirect_url>` and you should call `{WEB_FETCH_NAME}` again with that URL.
 - This tool is read-only and does not modify any files.
"""


def _get_auth_headers_for_url(url: str) -> dict[str, str]:
    """
    Return authentication headers configured for the given URL's domain.

    Matching is exact: a configured domain of ``context7.com`` matches
    only ``context7.com`` and not ``api.context7.com`` or ``notcontext7.com``.
    """
    hostname = urlparse(url).hostname or ""
    matched: list[tuple[str, dict[str, SecretStr]]] = []
    for domain, headers in site_settings.web_fetch_auth_headers.items():
        if hostname == domain:
            matched.append((domain, headers))
    # Merge from least-specific to most-specific so longer domains win.
    matched.sort(key=lambda item: len(item[0]))
    result: dict[str, str] = {}
    for _domain, headers in matched:
        result.update({key: value.get_secret_value() for key, value in headers.items()})
    return result


def _upgrade_http_to_https(url: str) -> str:
    parsed = urlparse(url)
    if parsed.scheme == "http":
        return urlunparse(("https", parsed.netloc, parsed.path, parsed.params, parsed.query, parsed.fragment))
    return url


def _is_valid_http_url(url: str) -> bool:
    try:
        parsed = urlparse(url)
    except ValueError:
        return False
    return parsed.scheme in {"http", "https"} and bool(parsed.netloc)


_MAX_REDIRECTS = 5
_MAX_RESPONSE_BYTES = 10 * 1024 * 1024
# Only zlib can stop mid-chunk at the size cap; httpx's own decoders inflate a whole chunk first.
_ACCEPT_ENCODING = "gzip, deflate"
_DECODABLE_ENCODINGS = frozenset({"gzip", "x-gzip", "deflate"})
_COMPRESSIONS = _DECODABLE_ENCODINGS | {"br", "zstd", "compress", "x-compress"}


class _CrossHostRedirectError(Exception):
    def __init__(self, url: str) -> None:
        super().__init__(url)
        self.url = url


class _FetchError(ValueError):
    """A fetch that gives the agent no page. Its message is for the agent; the rest is for the log."""

    def __init__(self, message: str, *, reason: str, status: int | None = None) -> None:
        super().__init__(message)
        self.reason = reason
        self.status = status


class _BinaryFileError(_FetchError):
    pass


class _Document(NamedTuple):
    """What an address served, as text."""

    url: str
    content_type: str
    text: str

    @property
    def media_type(self) -> str:
        return self.content_type.partition(";")[0].strip().lower()

    @property
    def is_html(self) -> bool:
        if self.media_type:
            return self.media_type in _HTML_TYPES
        start = self.text[:200].lower()
        return "<html" in start or "<!doctype html" in start

    @property
    def is_markdown_page(self) -> bool:
        """Whether the site wrote the page as Markdown, instead of serving a Markdown file."""
        return self.media_type in _MARKDOWN_TYPES and not self._is_markdown_address

    @property
    def _is_markdown_address(self) -> bool:
        return urlparse(self.url).path.lower().endswith(_MARKDOWN_SUFFIXES)

    def page(self, fragment: str, limit: int) -> _Page:
        """The text to read, narrowed to the section ``fragment`` names when there is one. A page longer than
        ``limit`` characters lists its sections."""
        if self.is_html:
            return _html_page(self.text, fragment, limit)
        is_file = not self.is_markdown_page
        if self.media_type in _MARKDOWN_TYPES or self._is_markdown_address:
            return _MarkdownText(self.text).page(fragment, limit, is_file=is_file)
        note = f"#{fragment} was ignored: only HTML pages and Markdown can be narrowed to a section."
        return _Page(content=self.text, fragment_note=note if fragment else "", anchors=[], is_file=True)


class _PageFetcher:
    """
    GETs a page over public addresses only (see ``core.ssrf``), following same-host redirects, so neither a redirect
    nor a DNS answer that changes between hops reaches an internal service, and caps the decoded body.
    """

    def __init__(
        self,
        *,
        timeout_seconds: int,
        proxy_url: str | None,
        accept: str = _ACCEPT_MARKDOWN,
        extra_headers: dict[str, str] | None = None,
    ):
        self._timeout_seconds = timeout_seconds
        self._proxy_url = proxy_url
        self._accept = accept
        self._extra_headers = extra_headers or {}

    async def fetch(self, url: str) -> _Document:
        response, body = await self._follow(url, redirects_left=_MAX_REDIRECTS)
        encoding = response.encoding or "utf-8"
        if body.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
            encoding = "utf-16"
        document = _Document(url, response.headers.get("content-type", ""), body.decode(encoding, errors="replace"))
        if file_type := self._binary_type(body, encoding, document.media_type):
            raise _BinaryFileError(
                f"{url} is a binary file ({file_type}), which {WEB_FETCH_NAME} can't read",
                reason=file_type,
                status=response.status_code,
            )
        return document

    @staticmethod
    def _binary_type(body: bytes, encoding: str, declared: str) -> str | None:
        """The media type of a ``body`` that isn't text, from its bytes first: the ``declared`` one can be wrong."""
        try:
            has_nul, is_decodable = "\0" in body.decode(encoding), True
        except UnicodeError:
            has_nul, is_decodable = b"\0" in body, False
        # Clean text comes first: ``filetype`` takes any text that starts with "BM" for a bitmap.
        if is_decodable and not has_nul and not body.startswith(b"%PDF-"):
            return None
        if kind := filetype.guess(body):
            return kind.mime
        is_declared_text = _TEXT_TYPE.match(declared) is not None
        if not has_nul or (is_declared_text and is_decodable):
            return None
        return declared if declared and not is_declared_text else "application/octet-stream"

    async def _follow(self, url: str, *, redirects_left: int) -> tuple[Response, bytes]:
        from httpx import HTTPError, InvalidURL

        try:
            response, body = await self._get(url)
        except BlockedAddressError as e:
            raise _FetchError(
                f"Cannot fetch {url}: its host must resolve to {e.reach}. web_fetch runs outside the sandbox: reach "
                "a service you started in the sandbox with `bash` or the browser tools, if the run has them.",
                reason="blocked_address",
            ) from e
        except InvalidURL as e:
            raise _FetchError(f"{url} is not a valid URL", reason="invalid_url") from e
        except (HTTPError, OSError) as e:
            logger.warning("web_fetch could not fetch %s", url, exc_info=True)
            reason, explanation = self._failure(e)
            raise _FetchError(f"Failed to fetch {url}: {explanation}", reason=reason) from e

        status = response.status_code
        # Handle redirects manually so we can detect cross-host redirects.
        if location := self._redirect_location(response):
            try:
                target = urljoin(url, location)
                redirect_url = _upgrade_http_to_https(target)
            except ValueError as e:
                raise _FetchError(f"{url} redirects to a malformed address", reason="invalid_url", status=status) from e
            if redirect_url == url:
                where = "to itself" if target == url else "to plain HTTP, which web_fetch does not follow"
                raise _FetchError(f"{url} redirects {where}", reason="redirect_loop", status=status)
            if urlparse(redirect_url).netloc != urlparse(url).netloc:
                raise _CrossHostRedirectError(redirect_url)

            if redirects_left <= 0:
                raise _FetchError(
                    f"Too many redirects while fetching {url}", reason="too_many_redirects", status=status
                )

            # Same-host redirects are fine to follow automatically (e.g., path normalization).
            return await self._follow(redirect_url, redirects_left=redirects_left - 1)

        if status >= 400:
            raise _FetchError(f"Failed to fetch {url} - status code {status}", reason="http_status", status=status)
        return response, body

    async def _get(self, url: str) -> tuple[Response, bytes]:
        """
        GET ``url`` without following redirects; the body is read, up to ``_MAX_RESPONSE_BYTES``, only for a page.
        """
        from httpx import AsyncClient, AsyncHTTPTransport, Headers

        headers = Headers({"User-Agent": USER_AGENT, "Accept": self._accept})
        # An admin's own header for the domain replaces DAIV's, however its name is written.
        headers.update(self._extra_headers)
        headers["Accept-Encoding"] = _ACCEPT_ENCODING

        client = AsyncClient(**PublicOnlyRouting(AsyncHTTPTransport).client_options(proxy=self._proxy_url))
        async with client, client.stream("GET", url, headers=headers, timeout=self._timeout_seconds) as response:
            is_page = response.status_code < 400 and not self._redirect_location(response)
            body = await self._read_capped(response, url) if is_page else b""
        return response, body

    @staticmethod
    def _failure(error: Exception) -> tuple[str, str]:
        """The reason for the log, and its explanation for the agent."""
        from httpx import ConnectError, TimeoutException

        if isinstance(error, TimeoutException | TimeoutError):
            return "timeout", "the request timed out"
        if isinstance(error, ConnectError | OSError):
            return "connection_failed", "could not connect to the host"
        return "request_failed", "the request failed"

    @staticmethod
    def _redirect_location(response: Response) -> str | None:
        return (response.headers.get("location") or None) if response.is_redirect else None

    @staticmethod
    async def _read_capped(response: Response, url: str) -> bytes:
        """
        The decoded body, refused once it grows past ``_MAX_RESPONSE_BYTES``, however small it is compressed.

        A ``Content-Encoding`` token that names no compression, such as a misconfigured ``UTF-8``, is ignored, as
        httpx ignores it; a compression other than one gzip or deflate layer is refused, as it cannot be capped.
        """
        status = response.status_code
        too_large = _FetchError(
            f"Response from {url} is larger than {_MAX_RESPONSE_BYTES} bytes",
            reason="response_too_large",
            status=status,
        )
        declared = response.headers.get("content-length", "")
        if declared.isdigit() and int(declared) > _MAX_RESPONSE_BYTES:
            raise too_large
        codings = (coding.lower() for coding in response.headers.get_list("content-encoding", split_commas=True))
        compressions = [coding for coding in codings if coding in _COMPRESSIONS]
        encoding = compressions[0] if compressions else "identity"
        if len(compressions) > 1 or encoding not in {"identity", *_DECODABLE_ENCODINGS}:
            raise _FetchError(
                f"Response from {url} uses an unsupported content encoding: {', '.join(compressions)}",
                reason="unsupported_encoding",
                status=status,
            )
        body = bytearray()
        if encoding == "identity":
            async for data in response.aiter_raw():
                body += data
                if len(body) > _MAX_RESPONSE_BYTES:
                    raise too_large
            return bytes(body)
        decompressor = zlib.decompressobj(zlib.MAX_WBITS | 32)
        raw_deflate = False
        try:
            async for data in response.aiter_raw():
                while data:
                    try:
                        body += decompressor.decompress(data, _MAX_RESPONSE_BYTES + 1 - len(body))
                    except zlib.error:
                        if encoding != "deflate" or body or raw_deflate:
                            raise
                        # Some servers send "deflate" without its zlib header, as httpx's own decoder allows.
                        decompressor, raw_deflate = zlib.decompressobj(-zlib.MAX_WBITS), True
                        continue
                    data = decompressor.unconsumed_tail
                    if len(body) > _MAX_RESPONSE_BYTES:
                        raise too_large
        except zlib.error as e:
            logger.warning("web_fetch could not decode the %s response from %s", encoding, url, exc_info=True)
            raise _FetchError(
                f"Failed to decode the {encoding} response from {url}", reason="undecodable", status=status
            ) from e
        return bytes(body)


class _FetchCache:
    """What ``web_fetch`` keeps for the site's cache time: each page as its site served it, and each answer about one.

    The allowed internal networks and the URL's auth headers are part of every key, so that a change to them stops
    serving what was fetched under the old ones. The models are left out on purpose: after a change of model, answers
    go stale until the cache time ends.
    """

    def __init__(self, auth_headers: dict[str, str]) -> None:
        networks = sorted(str(network) for network in site_settings.allowed_internal_networks)
        self._access = [networks, sorted(auth_headers.items())]

    async def page(self, url: str, accept: str) -> _Document | None:
        served = await self._get(self._key("page", url, accept))
        return _Document(url, *served) if served is not None else None

    async def keep_page(self, document: _Document, accept: str) -> None:
        await self._set(self._key("page", document.url, accept), (document.content_type, document.text))

    async def answer(self, url: str, prompt: str, start: int) -> str | None:
        return await self._get(self._key("answer", url, str(start), prompt))

    async def keep_answer(self, url: str, prompt: str, start: int, answer: str) -> None:
        await self._set(self._key("answer", url, str(start), prompt), answer)

    def _key(self, kind: str, *parts: str) -> str:
        # As JSON, so that no prompt can read as another prompt plus the networks allowed.
        scope = json.dumps([*parts, *self._access])
        return f"web_fetch:{kind}:{hashlib.sha256(scope.encode()).hexdigest()}"

    @staticmethod
    async def _get(key: str) -> Any:
        try:
            return await cache.aget(key)
        except Exception:
            # Safe to continue: the site, or a model, is asked again.
            logger.exception("web_fetch could not read its cache.")
            return None

    @staticmethod
    async def _set(key: str, value: Any) -> None:
        try:
            await cache.aset(key, value, timeout=site_settings.web_fetch_cache_ttl_seconds)
        except Exception:
            # Safe to continue: the call has its result, and only a later one pays for it again.
            logger.exception("web_fetch could not write its cache.")


class _Page(NamedTuple):
    """The text of a page or file, or of one of its sections."""

    content: str
    fragment_note: str
    anchors: list[str]
    """The sections to read instead, listed only when ``content`` is too long to give at once."""
    section: str = ""
    """The fragment ``content`` was narrowed to."""
    is_file: bool = False
    """Whether the agent gets ``content`` as it is, whatever it asks."""
    left_out: int = 0
    """The characters of the page's text outside the lone ``<article>`` that ``content`` was taken from."""

    @property
    def subject(self) -> str:
        if self.section:
            return f"#{self.section} section"
        if self.left_out:
            return "article"
        return "file" if self.is_file else "page"

    @property
    def note(self) -> str:
        """What the agent is told about how ``content`` was picked: sentences that end in a space, or nothing."""
        fragment_note = f"{self.fragment_note} " if self.fragment_note else ""
        if not self.left_out:
            return fragment_note
        return (
            f"{fragment_note}Only the page's <article> was read: {self.left_out:,} characters of text outside it, "
            "besides menus, sidebars, header and footer, were left out. "
        )

    def part(self, start: int, limit: int) -> _Part:
        return _Part(self, start, self.content[start : start + limit])


class _Part(NamedTuple):
    """The stretch of a page or file that one call reads, and what the agent is told about the rest."""

    page: _Page
    start: int
    text: str

    @property
    def _end(self) -> int:
        return self.start + len(self.text)

    @property
    def _is_whole(self) -> bool:
        return len(self.text) == len(self.page.content)

    def contents(self, url: str, *, unanswered: bool = False) -> str:
        """The text itself. The session page knows it, and whether it is a file's, by its ``Contents of`` line, with
        at most one line above: ``PAGE_DUMP_RE`` in ``tool-renderers.js``."""
        lead = ""
        if unanswered:
            lead = f"No model answered your prompt. {self._note('This is', ' and an empty prompt')}\n"
        elif self.page.note or not self._is_whole:
            lead = f"Note: {self._note('This is', '')}\n"
        source = f"the file {url}" if self.page.is_file else url
        return f"{lead}Contents of {source}:\n{self.text}{self._sections}"

    def answered(self, answer: str) -> str:
        """A model's ``answer`` about the text."""
        if self._is_whole and not self.page.note:
            return answer
        note = self._note("This answer covers", "; an empty prompt gives the text itself")
        return f"Note: {note}\n{answer}{self._sections}"

    def _note(self, opening: str, how: str) -> str:
        """How much of the page the text is; ``opening`` and ``how`` word it for a part."""
        if self._is_whole:
            return f"{self.page.note}This is the whole {self.page.subject}."
        size = f"{len(self.page.content):,}"
        extent = (
            f"characters {self.start:,} to {self._end:,} of its {size}"
            if self.start
            else f"the first {self._end:,} of its {size} characters"
        )
        onward = (
            f"To read on, call {WEB_FETCH_NAME} again with the same URL and start_index={self._end}"
            if self._end < len(self.page.content)
            else f"It ends there; to read what comes before, call {WEB_FETCH_NAME} again with a lower start_index"
        )
        return f"{self.page.note}{opening} only a part of the {self.page.subject}: {extent}. {onward}{how}."

    @property
    def _sections(self) -> str:
        anchors = self.page.anchors
        if self._is_whole or not anchors:
            return ""
        lines, room = [], _MAX_LISTED_ANCHORS_CHARS
        for anchor in anchors[:_MAX_LISTED_ANCHORS]:
            room -= len(anchor)
            if room < 0:
                break
            lines.append(f"- {anchor}")
        if left := len(anchors) - len(lines):
            lines.append(f"- ... and {left} more")
        kind = "Subsections" if self.page.section else "Sections"
        return f"\n\n---\n{kind} to read alone, by adding the anchor to the URL as a #fragment:\n" + "\n".join(lines)


class _PageModels:
    """The site's models that answer a prompt about a page: the web fetch model, then its fallback model."""

    def __init__(self) -> None:
        primary = canonical_model_spec(site_settings.web_fetch_model_name)
        fallback = canonical_model_spec(site_settings.web_fetch_fallback_model_name)
        self._models = [("summarised", primary)] if primary else []
        if fallback and fallback != primary:
            self._models.append(("summarised_by_fallback", fallback))

    async def answer(self, *, url: str, content: str, prompt: str) -> tuple[str, str] | None:
        """``(outcome, answer)`` from the first model that gives one, or ``None`` when none does."""
        if not self._models:
            logger.error(
                "web_fetch has no model to answer with "
                "(check DAIV_WEB_FETCH_MODEL_NAME / _FALLBACK_MODEL_NAME); returning page text instead."
            )
            return None
        messages: list[BaseMessage] = [
            SystemMessage(
                content=(
                    "You process web pages for users. Use the page content to answer the user's prompt.\n"
                    "Be concise. If the content doesn't contain the answer, say so."
                )
            ),
            HumanMessage(content=f"URL: {url}\n\n<PageContent>\n{content}\n</PageContent>\n\nPrompt:\n{prompt}"),
        ]
        for outcome, name in self._models:
            if answer := await self._ask(name, messages):
                return outcome, answer
        return None

    @staticmethod
    async def _ask(name: str, messages: list[BaseMessage]) -> str:
        """The model's answer, or an empty string when it gives none: the caller has the next model or the page."""
        try:
            model = get_model(model=name, timeout=WEB_FETCH_MODEL_TIMEOUT_SECONDS, max_retries=0, short_slot_wait=True)
            answer = str((await model.ainvoke(messages)).text)
        except Exception:
            logger.exception("web_fetch model %r failed to answer.", name)
            return ""
        if not answer.strip():
            logger.error("web_fetch model %r returned no answer text.", name)
            return ""
        return answer


class _PageReader:
    """Reads pages and files, from the cache while it holds them."""

    def __init__(self, fetch_cache: _FetchCache, auth_headers: dict[str, str]) -> None:
        self._cache = fetch_cache
        self._auth_headers = auth_headers

    async def read(self, url: str, fragment: str, limit: int) -> _Page:
        document = await self._document(url, _ACCEPT_MARKDOWN)
        page = await asyncio.to_thread(document.page, fragment, limit)
        if fragment and not page.section and document.is_markdown_page:
            return await self._html_section(url, fragment, limit) or page
        return page

    async def _html_section(self, url: str, fragment: str, limit: int) -> _Page | None:
        """The section in the page's HTML: the Markdown that a site makes of a page often lacks its anchors."""
        try:
            document = await self._document(url, _ACCEPT_HTML)
            if not document.is_html:
                return None
            page = await asyncio.to_thread(document.page, fragment, limit)
        except _FetchError, _CrossHostRedirectError:
            logger.warning("web_fetch could not look for #%s in the HTML of %s", fragment, url, exc_info=True)
            return None
        except Exception:
            # Safe to continue: the caller has the Markdown page.
            logger.exception("web_fetch could not read #%s from the HTML of %s", fragment, url)
            return None
        return page if page.section else None

    async def _document(self, url: str, accept: str) -> _Document:
        if (cached := await self._cache.page(url, accept)) is not None:
            return cached
        document = await _PageFetcher(
            timeout_seconds=site_settings.web_fetch_timeout_seconds,
            proxy_url=automation_env_settings.WEB_FETCH_PROXY_URL,
            accept=accept,
            extra_headers=self._auth_headers,
        ).fetch(url)
        await self._cache.keep_page(document, accept)
        return document


class _MarkdownHeading(NamedTuple):
    start: int
    level: int
    title: str
    anchors: list[str]
    """The anchors a link can name it by, the ones its author wrote first."""


class _MarkdownText:
    """A Markdown text, by its sections."""

    # A page can hold a line of megabytes, on which the patterns below would take hours.
    _MAX_HEADING_CHARS = 500
    _FRONT_MATTER = re.compile(r"\A---\r?\n.*?\n---\r?\n", re.DOTALL)
    _FENCE = re.compile(r" {0,3}(?:(?:[-*+]|\d{1,9}[.)])[ \t]++)*+(`{3,}(?=[^`]*$)|~{3,})")
    _HEADING = re.compile(r" {0,3}(#{1,6})(?:[ \t]|$)")
    _UNDERLINE = re.compile(r" {0,3}(?:(=+)|-+)$")
    _NOT_A_TITLE = re.compile(r"\s*(?:$|[>|<]|[-*+] )")
    _ANCHOR_LINE = re.compile(r"\s*(?:<a\b[^>]*>\s*(?:</a>\s*)?)+$")
    _ANCHOR = re.compile(r"""\{#([^\s}]+)\}|<[^>]*\b(?:id|name)=["']([^"']+)["']""")
    _HEADING_LINK = re.compile(r"\[([^\]]*)\]\(#([^)\s]++)[^)]*\)")
    _MARKUP = re.compile(r"\{#[^}]*\}|!\[[^\]]*\]\([^)]*\)|<[^>]+>")
    _LINK = re.compile(r"\[([^\]]*)\]\([^)]*\)")

    def __init__(self, text: str) -> None:
        self._text = text
        self._slugs: Counter[str] = Counter()

    def page(self, fragment: str, limit: int, *, is_file: bool) -> _Page:
        if fragment and (found := self._section(unquote(fragment))):
            content, headings = found
            anchors = self._listed(headings) if len(content) > limit and not is_file else []
            return _Page(content, fragment_note="", anchors=anchors, section=fragment, is_file=is_file)
        anchors = []
        if len(self._text) > limit and not is_file:
            anchors = self._listed([h for h in self._headings if h.level <= len(_LISTED_HEADING_TAGS)])
        note = f"The {'file' if is_file else 'page'} has no #{fragment} section." if fragment else ""
        return _Page(self._text, fragment_note=note, anchors=anchors, is_file=is_file)

    @cached_property
    def _headings(self) -> list[_MarkdownHeading]:
        return list(self._parse())

    def _section(self, anchor: str) -> tuple[str, list[_MarkdownHeading]] | None:
        """The text from the heading ``anchor`` names to the next one of its level or higher, and the headings in it."""
        index = next((i for i, heading in enumerate(self._headings) if anchor in heading.anchors), None)
        if index is None:
            return None
        opening, after = self._headings[index], self._headings[index + 1 :]
        size = next((i for i, heading in enumerate(after) if heading.level <= opening.level), len(after))
        end = after[size].start if size < len(after) else len(self._text)
        return self._text[opening.start : end], after[:size]

    @staticmethod
    def _listed(headings: list[_MarkdownHeading]) -> list[str]:
        return [f"#{heading.anchors[0]}  {heading.title}" for heading in headings if heading.anchors]

    def _parse(self) -> Iterator[_MarkdownHeading]:
        front_matter = self._FRONT_MATTER.match(self._text)
        position = front_matter.end() if front_matter else 0
        fence, above, above_start = "", "", position
        anchors_above: list[str] = []
        for line in self._text[position:].splitlines(keepends=True):
            start, position, line = position, position + len(line), line.rstrip()
            if fence:
                closing = line.strip()
                if closing.startswith(fence) and not closing.strip(fence[0]):
                    fence = ""
                continue
            if opened := self._FENCE.match(line):
                fence, above, anchors_above = opened[1], "", []
                continue
            follows_text = bool(above) and not self._is_anchor_line(above)
            if marked := self._HEADING.match(line):
                source = self._without_closing(line[marked.end(1) :].strip())
                yield self._heading(start, len(marked[1]), source, [] if follows_text else anchors_above)
                above, anchors_above = "", []
                continue
            if (underline := self._UNDERLINE.match(line)) and not self._NOT_A_TITLE.match(above):
                yield self._heading(above_start, 1 if underline[1] else 2, above, anchors_above)
                above, anchors_above = "", []
                continue
            if self._is_anchor_line(line):
                anchors_above.extend(self._anchors_in(line))
            elif follows_text:
                anchors_above = []
            above, above_start = line, start

    @staticmethod
    def _without_closing(title: str) -> str:
        """``title`` less the ``##`` that may close its line."""
        opened = title.rstrip("#")
        return opened.rstrip() if not opened or opened[-1].isspace() else title

    def _is_anchor_line(self, line: str) -> bool:
        return len(line) <= self._MAX_HEADING_CHARS and self._ANCHOR_LINE.match(line) is not None

    def _heading(self, start: int, level: int, source: str, anchors_above: list[str]) -> _MarkdownHeading:
        source = source[: self._MAX_HEADING_CHARS]
        title = self._plain(source)
        slug = re.sub(r"[^\w\- ]", "", title.lower()).strip().replace(" ", "-")
        repeated = self._slugs[slug]
        self._slugs[slug] += 1
        slugs = [f"{slug}-{repeated}" if repeated else slug] if slug else []
        # Any other link in a heading leads to another section, as in "See [Install](#install)".
        links = [
            anchor
            for text, anchor in self._HEADING_LINK.findall(source)
            if self._plain(text) == title or _is_permalink_text(text)
        ]
        return _MarkdownHeading(start, level, title, [*self._anchors_in(source), *links, *anchors_above, *slugs])

    @classmethod
    def _plain(cls, source: str) -> str:
        return " ".join(cls._LINK.sub(r"\1", cls._MARKUP.sub("", source)).split())

    @classmethod
    def _anchors_in(cls, source: str) -> list[str]:
        return [next(filter(None, groups)) for groups in cls._ANCHOR.findall(source)]


def _html_page(html: str, fragment: str, limit: int) -> _Page:
    soup = BeautifulSoup(html, "html.parser")
    main, left_out = _main_content(soup)
    if fragment:
        # The copy ends where the main content does, so its last section doesn't run on into the footer.
        nodes = _section_nodes(copy.copy(main), fragment) if main is not soup else []
        nodes = nodes or _section_nodes(soup, fragment)
        if nodes and (content := _section_markdown(nodes)):
            anchors = _section_anchors(_subsection_headings(nodes)) if len(content) > limit else []
            return _Page(content=content, fragment_note="", anchors=anchors, section=fragment)
    content = _to_markdown(main)
    return _Page(
        content=content,
        fragment_note=f"The page has no #{fragment} section." if fragment else "",
        anchors=_section_anchors(main.find_all(_LISTED_HEADING_TAGS)) if len(content) > limit else [],
        left_out=left_out,
    )


def _main_content(soup: BeautifulSoup) -> tuple[Tag, int]:
    """
    The element that holds the page's main content, or the whole page when none does, and how many characters of text
    are left out with it: a lone ``<article>`` can be a small part of a page, while ``<main>`` is all of its content.
    """
    if (main := soup.select_one("main, [role~=main]")) is not None:
        return (main if _has_text(main) else soup), 0
    articles = soup.find_all("article", limit=2)
    if len(articles) == 1 and _has_text(articles[0]):
        return articles[0], _text_size_outside(soup, articles[0])
    return soup, 0


def _text_size_outside(soup: BeautifulSoup, content: Tag) -> int:
    """The characters of the page's text outside ``content``, less its menus, header, footer and sidebars."""
    size = 0
    pending: list[PageElement] = [soup]
    while pending:
        node = pending.pop()
        if isinstance(node, Tag):
            is_around = node.name in _AROUND_CONTENT_TAGS or not _AROUND_CONTENT_ROLES.isdisjoint(
                str(node.get("role", "")).split()
            )
            if node is not content and not is_around:
                pending.extend(node.children)
        # Its subclasses hold comments, scripts and styles.
        elif type(node) is NavigableString:
            size += len(node.strip())
    return size


def _to_markdown(node: Tag) -> str:
    return markdownify.MarkdownConverter(heading_style=markdownify.ATX).convert_soup(node)


def _heading_level(heading: Tag) -> int:
    return int(heading.name[1])


def _has_text(node: Tag) -> bool:
    return any(text.strip() for text in node.strings)


def _wrapped_heading(node: Tag | None) -> Tag | None:
    """The heading ``node`` only wraps (GitHub's ``div.markdown-heading``), else ``None``."""
    if node is None or (heading := node.find(_HEADING_TAGS)) is None:
        return None
    return heading if heading.get_text(strip=True) == node.get_text(strip=True) else None


def _section_heading(target: Tag) -> Tag | None:
    """The heading that opens the section ``target`` anchors, or ``None`` when ``target`` is the section itself."""
    if target.name in _HEADING_TAGS:
        return target
    if heading := target.find_parent(_HEADING_TAGS) or _wrapped_heading(target):
        return heading
    if _has_text(target):
        return None
    if heading := _wrapped_heading(target.parent):
        return heading
    following = target.find_next_sibling(_has_text)
    if following is not None and following.name in _HEADING_TAGS:
        return following
    return _wrapped_heading(following)


def _section_target(soup: Tag, fragment: str) -> Tag | None:
    fragment = unquote(fragment)
    target = soup.find(id=fragment) or soup.find(None, attrs={"name": fragment})
    if target is not None:
        return target
    links = soup.find_all("a", href=lambda href: href is not None and unquote(href) == f"#{fragment}")
    return next((link for link in links if _section_heading(link)), None)


def _section_nodes(soup: Tag, fragment: str) -> list[PageElement]:
    """
    The nodes of the section ``#fragment`` names, in page order; empty when the page has no such section.

    A heading's section runs to the next heading of the same or a higher level; an id on a container
    (Sphinx's ``<section id>``) is the whole container.
    """
    target = _section_target(soup, fragment)
    if target is None:
        return []
    heading = _section_heading(target)
    if heading is None:
        return [target]
    level = _heading_level(heading)
    end = heading.find_next(lambda tag: tag.name in _HEADING_TAGS and _heading_level(tag) <= level)
    return list(_nodes_between(heading, end))


def _nodes_between(start: PageElement, end: Tag | None) -> Iterator[PageElement]:
    """The outermost nodes from ``start`` up to ``end`` (exclusive; ``None`` is the page's end), in page order."""
    holds_end = {id(parent) for parent in end.parents} if end is not None else set()
    node: PageElement | None = start
    while node is not None and node is not end:
        if isinstance(node, Tag) and id(node) in holds_end:
            node = node.contents[0]
            continue
        yield node
        while node is not None and node.next_sibling is None:
            node = node.parent
        node = node.next_sibling if node is not None else None


def _section_markdown(nodes: list[PageElement]) -> str:
    section = BeautifulSoup("", "html.parser")
    for node in nodes:
        section.append(copy.copy(node))
    return _to_markdown(section).strip()


def _subsection_headings(nodes: list[PageElement]) -> list[Tag]:
    """The headings in a section, less the leading one when it outranks the rest (the section's own title)."""
    headings = [
        heading
        for node in nodes
        if isinstance(node, Tag)
        for heading in ([node] if node.name in _HEADING_TAGS else node.find_all(_HEADING_TAGS))
    ]
    if headings and all(_heading_level(heading) > _heading_level(headings[0]) for heading in headings[1:]):
        return headings[1:]
    return headings


def _is_permalink_text(text: str) -> bool:
    return not any(char.isalnum() for char in text)


def _is_permalink(link: Tag | None) -> bool:
    return link is not None and _is_permalink_text(link.get_text())


def _heading_anchor(heading: Tag) -> str | None:
    if anchor := heading.get("id"):
        return str(anchor)
    parent = heading.parent
    scope = heading
    # The identity check first keeps this linear: the wrapper test reads the parent's whole text.
    if parent is not None and parent.find(_HEADING_TAGS) is heading and _wrapped_heading(parent) is heading:
        scope = parent
    links = scope.find_all("a", href=_SELF_LINK)
    title = heading.get_text(strip=True)
    link = next((link for link in links if _is_permalink(link)), None) or next(
        (link for link in links if link.get_text(strip=True) == title), None
    )
    return str(link["href"])[1:] if link is not None else None


def _heading_text(heading: Tag) -> str:
    words = [
        text for text in heading.find_all(string=True) if not _is_permalink(text.find_parent("a", href=_SELF_LINK))
    ]
    return " ".join(" ".join(words).split()) or heading.get_text(" ", strip=True)


def _section_anchors(headings: Iterable[Tag]) -> list[str]:
    """``#anchor  Heading`` lines for the ``headings`` that have an anchor, deduplicated in page order."""
    lines = (f"#{anchor}  {_heading_text(heading)}" for heading in headings if (anchor := _heading_anchor(heading)))
    return list(dict.fromkeys(lines))


class _Result(NamedTuple):
    """
    One call's result: ``text`` is for the agent, and the rest is for the log.

    The outcome ``summarised`` is an answer from the web fetch model, ``summarised_by_fallback`` one from its fallback
    model, ``unanswered`` page text because no model answered, ``raw`` text that needed no model, and ``unreadable`` a
    binary file.
    """

    outcome: str
    text: str
    reason: str = ""
    status: int | None = None

    def log(self, url: str) -> None:
        why = f", reason={self.reason}" if self.reason else ""
        status = f", status={self.status}" if self.status is not None else ""
        logger.info(
            "[web_fetch] Tool result (outcome=%s, chars=%d, url=%s%s%s)", self.outcome, len(self.text), url, why, status
        )


@tool(WEB_FETCH_NAME, description=WEB_FETCH_TOOL_DESCRIPTION)
async def web_fetch_tool(
    url: Annotated[str, "A fully-formed URL (http/https). HTTP will be upgraded to HTTPS."],
    prompt: Annotated[str, "What you want to extract/analyze from the page. Empty returns its text."],
    start_index: Annotated[
        int, "Character of the text to start at, to read another part of a long page or file. 0 is the beginning."
    ] = 0,
) -> str:
    """
    Fetch a URL, then answer the prompt about a page with a small/fast model, or return a file's text.
    """
    url = url.strip()
    if _is_valid_http_url(url):
        url = _upgrade_http_to_https(url)
        result = await _web_fetch(url, prompt or "", max(start_index, 0))
    else:
        result = _Result(
            "invalid_url", "error: Invalid URL. Provide a fully-formed http(s) URL (e.g., https://example.com)."
        )
    result.log(url)
    return result.text


async def _web_fetch(url: str, prompt: str, start: int = 0) -> _Result:
    auth_headers = _get_auth_headers_for_url(url)
    fetch_cache = _FetchCache(auth_headers)
    asks = bool(prompt.strip())
    if asks and (cached := await fetch_cache.answer(url, prompt, start)) is not None:
        return _Result("cached", cached)

    limit = site_settings.web_fetch_max_content_chars
    text_limit = min(limit, _MAX_TEXT_CHARS)
    page_url, fragment = urldefrag(url)
    try:
        page = await _PageReader(fetch_cache, auth_headers).read(page_url, fragment, text_limit)
    except _CrossHostRedirectError as e:
        redirect_url = e.url
        if fragment and not urlparse(redirect_url).fragment:
            redirect_url += f"#{fragment}"
        # Special format required by the webfetch tool prompt.
        return _Result("redirect", f"<redirect_url>{redirect_url}</redirect_url>")
    except _BinaryFileError as e:
        return _Result("unreadable", f"error: {e}.", e.reason, e.status)
    except _FetchError as e:
        return _Result("fetch_error", f"error: Failed to fetch URL: {e}", e.reason, e.status)
    except Exception:
        logger.exception("web_fetch could not read %s", url)
        return _Result("fetch_error", f"error: Failed to fetch URL: {url} could not be read", "unexpected")

    size = len(page.content)
    if start and start >= size:
        return _Result(
            "past_end", f"error: start_index={start} is past the end of the {page.subject}: it has {size:,} characters."
        )
    if page.is_file or not asks:
        return _Result("raw", page.part(start, text_limit).contents(url))

    part = page.part(start, limit)
    answered = await _PageModels().answer(url=url, content=part.text, prompt=prompt)
    if answered is None:
        shown = page.part(start, min(limit, _MAX_UNANSWERED_CHARS))
        return _Result("unanswered", shown.contents(url, unanswered=True))
    outcome, answer = answered
    text = part.answered(answer)
    await fetch_cache.keep_answer(url, prompt, start, text)
    return _Result(outcome, text)


class WebFetchMiddleware(AgentMiddleware):
    """
    Middleware to add the web_fetch tool to the agent.
    """

    def __init__(self) -> None:
        self.tools = [web_fetch_tool]

    async def awrap_model_call(
        self, request: ModelRequest, handler: Callable[[ModelRequest], Awaitable[ModelResponse]]
    ) -> ModelResponse:
        system_prompt = ""
        if request.system_prompt:
            system_prompt = request.system_prompt + "\n\n"
        system_prompt += WEB_FETCH_SYSTEM_PROMPT

        return await handler(request.override(system_prompt=system_prompt))
