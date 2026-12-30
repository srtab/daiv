from __future__ import annotations

import asyncio
import copy
import hashlib
import logging
import re
import zlib
from typing import TYPE_CHECKING, Annotated, NamedTuple
from urllib.parse import unquote, urldefrag, urljoin, urlparse, urlunparse

from django.core.cache import cache

import markdownify
from bs4 import BeautifulSoup, Tag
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

# Tighter than the site-wide model timeout, and asked without retries: the page is already size-bounded, and
# the fallback model or the page's own text stands in for a model that fails.
WEB_FETCH_MODEL_TIMEOUT_SECONDS = 60

_HEADING_TAGS = ("h1", "h2", "h3", "h4", "h5", "h6")
_LISTED_HEADING_TAGS = ("h1", "h2", "h3")
_MAX_LISTED_ANCHORS = 60
_MAX_UNANSWERED_CHARS = 10_000
_SELF_LINK = re.compile(r"^#.+")

WEB_FETCH_TOOL_DESCRIPTION = """\
Fetch content from a specified URL and process it using an AI model.

- Takes a URL and a prompt as input
- Fetches the URL content, converts HTML to markdown
- Processes the content with the prompt using a small, fast model
- Returns the model's response about the content
- Caches the full tool response (by URL + prompt) using Django's cache backend

Usage notes:
  - The URL must be a fully-formed valid URL
  - HTTP URLs will be automatically upgraded to HTTPS
  - A `#fragment` naming a section anchor of an HTML page (e.g. https://docs.example.com/releases/#breaking-changes) \
processes only that section; a page too large to process lists the section anchors it has
  - This tool is read-only and does not modify any files
  - When a URL redirects to a different host, the tool will inform you and provide the redirect URL in a special format:
      <redirect_url>https://new-host.example/path</redirect_url>"""


WEB_FETCH_SYSTEM_PROMPT = f"""\
## Web Fetch tool `{WEB_FETCH_NAME}`

Use the `{WEB_FETCH_NAME}` tool (load it via `tool_search` if it is not loaded) to retrieve and analyze web content.

Usage notes:
 - Provide a fully-formed URL.
 - HTTP URLs will be upgraded to HTTPS.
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
    parsed = urlparse(url)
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


class _PageFetcher:
    """
    GETs a page over public addresses only (see ``core.ssrf``), following same-host redirects, so neither a redirect
    nor a DNS answer that changes between hops reaches an internal service, and caps the decoded body.
    """

    def __init__(self, *, timeout_seconds: int, proxy_url: str | None, extra_headers: dict[str, str] | None = None):
        self._timeout_seconds = timeout_seconds
        self._proxy_url = proxy_url
        self._headers = {"User-Agent": USER_AGENT, **(extra_headers or {}), "Accept-Encoding": _ACCEPT_ENCODING}

    async def fetch(self, url: str, *, redirects_left: int = _MAX_REDIRECTS) -> tuple[str, str, str]:
        """
        Returns (final_url, content_type, page_raw).
        """
        from httpx import HTTPError

        try:
            response, body = await self._get(url)
        except BlockedAddressError as e:
            raise ValueError(
                f"Cannot fetch {url}: its host must resolve to {e.reach}. web_fetch runs outside the sandbox: reach "
                "a service you started in the sandbox with `bash` or the browser tools, if the run has them."
            ) from e
        except (HTTPError, OSError) as e:
            logger.warning("web_fetch could not fetch %s", url, exc_info=True)
            raise ValueError(f"Failed to fetch {url}: {self._failure_reason(e)}") from e

        # Handle redirects manually so we can detect cross-host redirects.
        if location := self._redirect_location(response):
            target = urljoin(url, location)
            redirect_url = _upgrade_http_to_https(target)
            if redirect_url == url:
                reason = "to itself" if target == url else "to plain HTTP, which web_fetch does not follow"
                raise ValueError(f"{url} redirects {reason}")
            if urlparse(redirect_url).netloc != urlparse(url).netloc:
                raise _CrossHostRedirectError(redirect_url)

            if redirects_left <= 0:
                raise ValueError(f"Too many redirects while fetching {url}")

            # Same-host redirects are fine to follow automatically (e.g., path normalization).
            return await self.fetch(redirect_url, redirects_left=redirects_left - 1)

        if response.status_code >= 400:
            raise ValueError(f"Failed to fetch {url} - status code {response.status_code}")

        return (
            str(response.url),
            response.headers.get("content-type", ""),
            body.decode(response.encoding or "utf-8", errors="replace"),
        )

    async def _get(self, url: str) -> tuple[Response, bytes]:
        """
        GET ``url`` without following redirects; the body is read, up to ``_MAX_RESPONSE_BYTES``, only for a page.
        """
        from httpx import AsyncClient, AsyncHTTPTransport

        client = AsyncClient(**PublicOnlyRouting(AsyncHTTPTransport).client_options(proxy=self._proxy_url))
        async with client, client.stream("GET", url, headers=self._headers, timeout=self._timeout_seconds) as response:
            is_page = response.status_code < 400 and not self._redirect_location(response)
            body = await self._read_capped(response, url) if is_page else b""
        return response, body

    @staticmethod
    def _failure_reason(error: Exception) -> str:
        from httpx import ConnectError, TimeoutException

        if isinstance(error, TimeoutException | TimeoutError):
            return "the request timed out"
        if isinstance(error, ConnectError | OSError):
            return "could not connect to the host"
        return "the request failed"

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
        too_large = ValueError(f"Response from {url} is larger than {_MAX_RESPONSE_BYTES} bytes")
        declared = response.headers.get("content-length", "")
        if declared.isdigit() and int(declared) > _MAX_RESPONSE_BYTES:
            raise too_large
        codings = (coding.lower() for coding in response.headers.get_list("content-encoding", split_commas=True))
        compressions = [coding for coding in codings if coding in _COMPRESSIONS]
        encoding = compressions[0] if compressions else "identity"
        if len(compressions) > 1 or encoding not in {"identity", *_DECODABLE_ENCODINGS}:
            raise ValueError(f"Response from {url} uses an unsupported content encoding: {', '.join(compressions)}")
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
            raise ValueError(f"Failed to decode the {encoding} response from {url}") from e
        return bytes(body)


def _cache_scope() -> str:
    """The allowed internal networks, in cache keys, so that narrowing them stops serving pages fetched from them."""
    networks = ",".join(sorted(str(network) for network in site_settings.allowed_internal_networks))
    return f"\n{networks}" if networks else ""


def _cache_key_for_response(*, url: str, prompt: str) -> str:
    digest = hashlib.sha256(f"{url}\n{prompt}{_cache_scope()}".encode()).hexdigest()
    return f"web_fetch:response:{digest}"


def _get_cached_response(*, url: str, prompt: str) -> str | None:
    return cache.get(_cache_key_for_response(url=url, prompt=prompt))


def _set_cached_response(*, url: str, prompt: str, response: str) -> None:
    cache.set(
        _cache_key_for_response(url=url, prompt=prompt), response, timeout=site_settings.web_fetch_cache_ttl_seconds
    )


def _cache_key_for_page(url: str) -> str:
    return f"web_fetch:page:{hashlib.sha256(f'{url}{_cache_scope()}'.encode()).hexdigest()}"


class _Page(NamedTuple):
    content: str
    fragment_note: str
    anchors: list[str]
    """Anchors to fetch instead, listed only when ``content`` is over the size limit."""
    section: str = ""
    """The fragment ``content`` was narrowed to."""

    def unanswered_text(self, url: str) -> str:
        """The start of the page, marked as not answered. The session page knows it by its first words:
        ``PAGE_DUMP_RE`` in ``tool-renderers.js``."""
        subject = f"#{self.section} section" if self.section else "page"
        text, size = self.content[:_MAX_UNANSWERED_CHARS], len(self.content)
        lines = ["No model answered your prompt."]
        if self.fragment_note:
            lines.append(self.fragment_note)
        if len(text) < size:
            lines.append(f"This is only a part of the {subject}: the first {len(text):,} of its {size:,} characters.")
        else:
            lines.append(f"This is the whole {subject}.")
        return f"{' '.join(lines)}\nContents of {url}:\n{text}"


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
            model = get_model(model=name, timeout=WEB_FETCH_MODEL_TIMEOUT_SECONDS, max_retries=0)
            answer = str((await model.ainvoke(messages)).text)
        except Exception:
            logger.exception("web_fetch model %r failed to answer.", name)
            return ""
        if not answer.strip():
            logger.error("web_fetch model %r returned no answer text.", name)
            return ""
        return answer


async def _fetch_markdown_for_url(url: str, fragment: str = "") -> _Page:
    """
    Fetch the URL and return its markdown content (only the ``fragment`` section when the HTML has one).
    """
    page_key = _cache_key_for_page(url)
    if (cached := cache.get(page_key)) is not None:
        content_type, page_raw = cached
    else:
        auth_headers = _get_auth_headers_for_url(url)
        fetcher = _PageFetcher(
            timeout_seconds=site_settings.web_fetch_timeout_seconds,
            proxy_url=automation_env_settings.WEB_FETCH_PROXY_URL,
            extra_headers=auth_headers or None,
        )
        _final_url, content_type, page_raw = await fetcher.fetch(url)

    is_html = "<html" in page_raw[:200].lower() or ("text/html" in content_type) or not content_type
    if not is_html:
        note = f"#{fragment} was ignored: only HTML pages can be narrowed to a section." if fragment else ""
        return _Page(content=page_raw, fragment_note=note, anchors=[])
    page = await asyncio.to_thread(_html_page, page_raw, fragment, site_settings.web_fetch_max_content_chars)
    if page.anchors:
        # Listed anchors invite one fetch per section, which then reuse this body.
        cache.set(page_key, (content_type, page_raw), timeout=site_settings.web_fetch_cache_ttl_seconds)
    return page


def _html_page(html: str, fragment: str, max_chars: int) -> _Page:
    soup = BeautifulSoup(html, "html.parser")
    nodes = _section_nodes(soup, fragment) if fragment else []
    if nodes and (content := _section_markdown(nodes)):
        anchors = _section_anchors(_subsection_headings(nodes)) if len(content) > max_chars else []
        return _Page(content=content, fragment_note="", anchors=anchors, section=fragment)
    content = _to_markdown(soup)
    return _Page(
        content=content,
        fragment_note=f"The page has no #{fragment} section." if fragment else "",
        anchors=_section_anchors(soup.find_all(_LISTED_HEADING_TAGS)) if len(content) > max_chars else [],
    )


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


def _section_target(soup: BeautifulSoup, fragment: str) -> Tag | None:
    fragment = unquote(fragment)
    target = soup.find(id=fragment) or soup.find(None, attrs={"name": fragment})
    if target is not None:
        return target
    links = soup.find_all("a", href=lambda href: href is not None and unquote(href) == f"#{fragment}")
    return next((link for link in links if _section_heading(link)), None)


def _section_nodes(soup: BeautifulSoup, fragment: str) -> list[PageElement]:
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


def _is_permalink(link: Tag | None) -> bool:
    return link is not None and not any(char.isalnum() for char in link.get_text())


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


def _too_large_message(page: _Page) -> str:
    subject = f"The #{page.section} section" if page.section else "Page content"
    lines = [
        f"error: {subject} is too large to analyze in one pass ({len(page.content):,} characters; "
        f"the limit is {site_settings.web_fetch_max_content_chars:,})."
    ]
    if page.fragment_note:
        lines.append(page.fragment_note)
    if page.anchors:
        pick = "one of its subsections" if page.section else "one section"
        lines.append(f"Fetch {pick} instead by adding its anchor to the URL as a #fragment:")
        lines.extend(page.anchors[:_MAX_LISTED_ANCHORS])
        if len(page.anchors) > _MAX_LISTED_ANCHORS:
            lines.append(f"... and {len(page.anchors) - _MAX_LISTED_ANCHORS} more")
    else:
        lines.append("Fetch a narrower URL instead, such as a single release, file or section page.")
    return "\n".join(lines)


@tool(WEB_FETCH_NAME, description=WEB_FETCH_TOOL_DESCRIPTION)
async def web_fetch_tool(
    url: Annotated[str, "A fully-formed URL (http/https). HTTP will be upgraded to HTTPS."],
    prompt: Annotated[str, "What you want to extract/analyze from the page."],
) -> str:
    """
    Fetch a URL, convert HTML to markdown, then answer the given prompt using a small/fast model.
    """
    url = _upgrade_http_to_https(url.strip())
    outcome, result = await _web_fetch(url, prompt or "")
    logger.info("[web_fetch] Tool result (outcome=%s, chars=%d, url=%s)", outcome, len(result), url)
    return result


async def _web_fetch(url: str, prompt: str) -> tuple[str, str]:
    """
    Return ``(outcome, tool result)`` for one fetch; the outcome only labels the log line.

    ``summarised`` is an answer from the web fetch model, ``summarised_by_fallback`` one from its fallback model,
    ``unanswered`` page text because no model answered, and ``raw`` page text that needed no model.
    """
    if not _is_valid_http_url(url):
        return "invalid_url", "error: Invalid URL. Provide a fully-formed http(s) URL (e.g., https://example.com)."

    # The models are deliberately not part of the (url, prompt) key: to get fresh answers after changing one, bump
    # ``_cache_key_for_response``.
    if prompt.strip() and (cached := _get_cached_response(url=url, prompt=prompt)) is not None:
        return "cached", str(cached)

    page_url, fragment = urldefrag(url)
    try:
        page = await _fetch_markdown_for_url(page_url, fragment)
    except _CrossHostRedirectError as e:
        redirect_url = e.url
        if fragment and not urlparse(redirect_url).fragment:
            redirect_url += f"#{fragment}"
        # Special format required by the webfetch tool prompt.
        return "redirect", f"<redirect_url>{redirect_url}</redirect_url>"
    except Exception as e:
        return "fetch_error", f"error: Failed to fetch URL: {e}"

    # Safety guard: avoid silently truncating; point at the page's sections instead.
    if len(page.content) > site_settings.web_fetch_max_content_chars:
        return "too_large", _too_large_message(page)

    notice = f"Note: {page.fragment_note} This is the whole page.\n" if page.fragment_note else ""
    if not prompt.strip():
        return "raw", f"{notice}Contents of {url}:\n{page.content}"

    answered = await _PageModels().answer(url=url, content=page.content, prompt=prompt)
    if answered is None:
        return "unanswered", page.unanswered_text(url)
    outcome, answer = answered
    response_text = notice + answer
    try:
        _set_cached_response(url=url, prompt=prompt, response=response_text)
    except Exception:
        logger.exception("web_fetch could not cache the answer about %s; returning it uncached.", url)
    return outcome, response_text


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
