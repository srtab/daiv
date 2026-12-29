"""The Markdown of files DAIV didn't write, such as a skill's, as HTML an admin can safely open.

Stricter than ``render_markdown``, which shows what the agent wrote: raw HTML shows as text, a link stays only when it
is ``http(s)``, a heading of the file or another file of its set, and an image only when it is one of the set's.
"""

from __future__ import annotations

import html
import logging
import posixpath
import re
import secrets
from abc import ABC, abstractmethod
from collections import Counter, deque
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, ClassVar, NamedTuple
from urllib.parse import unquote, urlsplit
from xml.etree import ElementTree  # noqa: S405 -- it only builds elements

from django.utils.safestring import mark_safe

import nh3
from markdown import Markdown
from markdown.blockprocessors import OListProcessor
from markdown.extensions.tables import TableExtension, TableProcessor
from markdown.inlinepatterns import (
    IMAGE_LINK_RE,
    LINK_RE,
    ImageInlineProcessor,
    ImageReferenceInlineProcessor,
    LinkInlineProcessor,
    ReferenceInlineProcessor,
    ShortImageReferenceInlineProcessor,
    ShortReferenceInlineProcessor,
)
from markdown.preprocessors import Preprocessor
from markdown.treeprocessors import Treeprocessor

if TYPE_CHECKING:
    from collections.abc import Iterator, Sequence

    from django.utils.safestring import SafeString

logger = logging.getLogger("daiv.core")


class FileAddresses(ABC):
    """Where the files of one set are, for the links and images of its Markdown."""

    @abstractmethod
    def has(self, path: str) -> bool:
        """Whether the set has a file ``path``."""

    @abstractmethod
    def page_url(self, path: str) -> str:
        """The address of the page that shows ``path``."""

    @abstractmethod
    def image_url(self, path: str) -> str | None:
        """The address an ``img`` loads ``path`` from; ``None`` when it is no image, or has none."""


class MarkdownPart(NamedTuple):
    """What stands under one second-level heading."""

    title: str
    heading_id: str
    line_count: int
    html: SafeString


@dataclass(frozen=True)
class RenderedMarkdown:
    opening: SafeString
    """All of it when it has no ``parts``."""
    parts: tuple[MarkdownPart, ...] = ()


class UntrustedMarkdown:
    """The Markdown ``text`` of file ``path``.

    Args:
        text: The file's text, without its frontmatter.
        path: Where the file is in its set.
        addresses: Its set.
    """

    # The time a crafted file takes grows with the square of its length: this long, about a second.
    MAX_LENGTH: ClassVar[int] = 60_000
    HEADING_ID_PREFIX: ClassVar[str] = "file--"

    _TAGS: ClassVar[set[str]] = {
        *("h1", "h2", "h3", "h4", "h5", "h6", "p", "br", "hr", "blockquote", "pre", "code", "em", "strong", "span"),
        *("ul", "ol", "li", "table", "thead", "tbody", "tr", "th", "td", "a", "img"),
    }
    _ATTRIBUTES: ClassVar[dict[str, set[str]]] = {
        **{f"h{level}": {"id"} for level in range(1, 7)},
        "a": {"href", "target", "rel", "data-file"},
        "img": {"src", "alt"},
        "ol": {"start"},
    }

    def __init__(self, text: str, *, path: str, addresses: FileAddresses) -> None:
        self._text = text.replace("\r\n", "\n").replace("\r", "\n")
        self._path = path
        self._addresses = addresses

    def render(self, *, fold: bool) -> RenderedMarkdown | None:
        """``None`` when it is too long or can't be formatted, so it has to show as plain text.

        With ``fold``, two or more second-level headings split it into parts.
        """
        if len(self._text) > self.MAX_LENGTH:
            return None
        try:
            return self._render(fold=fold)
        except Exception:
            # Safe to continue: whoever opens the file reads its source.
            logger.warning("Could not format the Markdown file %r", self._path, exc_info=True)
            return None

    def _render(self, *, fold: bool) -> RenderedMarkdown:
        md = Markdown(extensions=[_BoundedTables()])
        md.parser.blockprocessors.register(_NumberedLists(md.parser), "olist", 40)
        md.preprocessors.deregister("html_block")
        for pattern in ("html", "entity", "automail"):
            md.inlinePatterns.deregister(pattern)
        md.inlinePatterns.register(_BoundedReferences(LINK_RE, md), "reference", 170)
        md.inlinePatterns.register(_BoundedLinks(LINK_RE, md), "link", 160)
        md.inlinePatterns.register(_BoundedImages(IMAGE_LINK_RE, md), "image_link", 150)
        md.inlinePatterns.register(_BoundedImageReferences(IMAGE_LINK_RE, md), "image_reference", 140)
        md.inlinePatterns.register(_BoundedShortReferences(LINK_RE, md), "short_reference", 130)
        md.inlinePatterns.register(_BoundedShortImageReferences(IMAGE_LINK_RE, md), "short_image_ref", 125)
        blocks = _InterruptingBlocks(md)
        md.preprocessors.register(blocks, "interrupting_blocks", 22)
        tree = _UntrustedTree(md, self._path, self._addresses, parts_of=blocks if fold else None)
        # After ``unescape``, the last built-in one: a backslash still hides part of an address before it.
        md.treeprocessors.register(tree, "untrusted", -10)

        opening, *bodies = md.convert(self._text).split(tree.part_mark)
        parts = (
            MarkdownPart(title, heading_id, line_count, self._clean(body))
            for (title, heading_id), line_count, body in zip(
                tree.part_headings, self._part_line_counts(blocks.part_starts), bodies, strict=False
            )
        )
        return RenderedMarkdown(self._clean(opening), tuple(parts))

    @classmethod
    def _clean(cls, rendered: str) -> SafeString:
        cleaned = nh3.clean(
            rendered, tags=cls._TAGS, attributes=cls._ATTRIBUTES, url_schemes={"http", "https"}, link_rel=None
        )
        return mark_safe(cleaned)  # noqa: S308 -- nh3.clean() sanitizes the HTML

    def _part_line_counts(self, starts: list[int]) -> list[int]:
        """How many lines stand under each of the second-level headings on the lines ``starts``."""
        lines = self._text.split("\n")
        return [
            len("\n".join(lines[start + 1 : end]).strip("\n").splitlines())
            for start, end in zip(starts, [*starts[1:], len(lines)], strict=False)
        ]


class _BoundedBrackets(LinkInlineProcessor):
    """Gives up on a file whose many links would each have too much of their paragraph searched.

    The library matches every bracket of a paragraph again after each link it replaces; this matches one at a time.
    """

    MAX_SEARCHED: ClassVar[int] = 10_000_000
    BRACKET: ClassVar[re.Pattern[str]] = re.compile(r"[\[\]]")

    def __init__(self, pattern: str, md: Markdown) -> None:
        super().__init__(pattern, md)
        self._searched = 0

    def _count_searched(self, length: int) -> None:
        self._searched += length
        if self._searched > self.MAX_SEARCHED:
            raise ValueError("too many links in one paragraph")

    def getText(self, data: str, index: int) -> tuple[str, int, bool]:  # noqa: N802
        depth = 1
        for bracket in self.BRACKET.finditer(data, index):
            depth += 1 if bracket[0] == "[" else -1
            if not depth:
                self._count_searched(bracket.end() - index)
                return data[index : bracket.start()], bracket.end(), True
        self._count_searched(len(data) - index)
        return data[index:], len(data), False


class _BoundedLinks(_BoundedBrackets):
    def getLink(self, data: str, index: int) -> tuple[str, str | None, int, bool]:  # noqa: N802
        href, title, end, is_closed = super().getLink(data, index)
        # A quote that isn't a title's is searched for to the end, though the link closes before it.
        is_searched_whole = not is_closed or any(quote in data[index:end] for quote in "'\"")
        self._count_searched((len(data) if is_searched_whole else end) - index)
        return href, title, end, is_closed


class _BoundedImages(_BoundedLinks, ImageInlineProcessor):
    pass


class _BoundedReferences(_BoundedBrackets, ReferenceInlineProcessor):
    pass


class _BoundedShortReferences(_BoundedBrackets, ShortReferenceInlineProcessor):
    pass


class _BoundedImageReferences(_BoundedBrackets, ImageReferenceInlineProcessor):
    pass


class _BoundedShortImageReferences(_BoundedBrackets, ShortImageReferenceInlineProcessor):
    pass


class _BoundedRows(TableProcessor):
    """Gives up on a table whose short rows would each be filled up to thousands of columns, and on a row whose every
    pipe would be compared with thousands of code spans."""

    MAX_CELLS: ClassVar[int] = 20_000
    MAX_COMPARED: ClassVar[int] = 1_000_000

    def __init__(self, *args: Any) -> None:
        super().__init__(*args)
        self._cells = 0

    def _build_row(self, row: str, parent: ElementTree.Element, align: Sequence[str | None]) -> None:
        self._cells += len(align)
        if self._cells > self.MAX_CELLS:
            raise ValueError("too many table cells")
        super()._build_row(row, parent, align)

    def _split(self, row: str) -> list[str]:
        if row.count("|") * row.count("`") > self.MAX_COMPARED:
            raise ValueError("too many pipes beside code in a table row")
        return super()._split(row)


class _BoundedTables(TableExtension):
    def extendMarkdown(self, md: Markdown) -> None:  # noqa: N802
        super().extendMarkdown(md)
        md.parser.blockprocessors.register(_BoundedRows(md.parser, self.getConfigs()), "table", 75)


class _NumberedLists(OListProcessor):
    """Starts a list at the number written: steps with code between them are lists of their own."""

    LAZY_OL = False


class _InterruptingBlocks(Preprocessor):
    """Lets a list or a table follow a paragraph without a blank line, a list nest by two spaces, and an item or a quote
    hold fenced code, as most Markdown is written.

    What an item holds is indented again by its depth, four spaces a level as the parser counts them.
    """

    ITEM: ClassVar[re.Pattern[str]] = re.compile(r"( *)([-*+]|\d+[.)]) +(?=\S)")
    FENCE: ClassVar[re.Pattern[str]] = re.compile(r"`{3,}[^`]*|~{3,}.*")
    QUOTE: ClassVar[re.Pattern[str]] = re.compile(r" *> ?")
    PART_HEADING: ClassVar[re.Pattern[str]] = re.compile(r"##(?!#)")
    LEVEL: ClassVar[str] = "    "
    NESTS_FROM: ClassVar[int] = 2
    CODE_FROM: ClassVar[int] = 8
    """Spaces past the innermost open item from which a line is that item's code, not a deeper item."""
    MAX_QUOTES: ClassVar[int] = 10

    def __init__(self, md: Markdown) -> None:
        super().__init__(md)
        self._stash = md.htmlStash
        self.part_starts: list[int] = []
        """The source's lines that are second-level headings."""

    def run(self, lines: list[str]) -> list[str]:
        return list(self._spaced(deque(lines)))

    def _spaced(self, following: deque[str], *, quotes: int = 0) -> Iterator[str]:
        line_count = len(following)
        open_indents: list[int] = []
        unclosed: dict[str, int] = {}
        # Whether the line is in a later paragraph of its item, which the next item can't follow right away.
        is_apart = False
        before = ""
        while following:
            line = following.popleft()
            if not quotes and self.PART_HEADING.match(line):
                self.part_starts.append(line_count - len(following) - 1)
            indent = len(line) - len(line.lstrip(" "))
            code_from = open_indents[-1] + self.CODE_FROM if open_indents else len(self.LEVEL)
            is_in_item = bool(open_indents) and indent > open_indents[0]
            if self._starts_table(line, before, following):
                yield ""
                before = ""
            item = self.ITEM.match(line)
            if item and self._is_item(item, before, open_indents):
                if before.strip() and (is_apart if open_indents else not before.startswith((" ", "#"))):
                    yield ""
                is_apart = False
                self._close(open_indents, indent - self.NESTS_FROM)
                text = line[item.end() :]
                if self.FENCE.fullmatch(text):
                    text = self._stashed_code(text, item.end(), following, ends_before=item.end())
                # The parser knows no ``1)``.
                line = f"{self.LEVEL * len(open_indents)}{item[2].replace(')', '.')} {text}"
                open_indents.append(indent)
            elif (
                (is_in_item or indent < len(self.LEVEL))
                and self.FENCE.fullmatch(line.lstrip())
                and (is_in_item or not self._is_stray(line.lstrip(), indent, following, unclosed))
            ):
                self._close(open_indents, indent - 1)
                yield ""
                code = self._stashed_code(line.lstrip(), indent, following, ends_before=indent if is_in_item else 0)
                yield self.LEVEL * len(open_indents) + code
                yield ""
                line = ""
            elif indent < code_from and quotes < self.MAX_QUOTES and self.QUOTE.match(line):
                if not before.strip():
                    self._close(open_indents, indent - 1)
                    is_apart = bool(open_indents)
                margin = self.LEVEL * len(open_indents) if is_apart and indent else " " * indent
                quoted = deque([self.QUOTE.sub("", line, count=1)])
                while following and self.QUOTE.match(following[0]):
                    quoted.append(self.QUOTE.sub("", following.popleft(), count=1))
                *earlier, line = [f"{margin}> {inner}" for inner in self._spaced(quoted, quotes=quotes + 1)]
                yield from earlier
            elif line.strip():
                if not before.strip():
                    self._close(open_indents, indent - 1)
                    is_apart = bool(open_indents)
                if is_apart and indent:
                    code_indent = indent - open_indents[-1] - self.CODE_FROM
                    code = self.LEVEL + " " * code_indent if code_indent >= 0 else ""
                    line = self.LEVEL * len(open_indents) + code + line.lstrip()
            yield line
            before = line

    def _is_item(self, item: re.Match[str], before: str, open_indents: list[int]) -> bool:
        """Whether ``item`` is one: right after a paragraph, only a bullet or number 1 opens a list."""
        if open_indents:
            return len(item[1]) < open_indents[-1] + self.CODE_FROM
        is_first = item[2] in ("-", "*", "+", "1.", "1)")
        return len(item[1]) < len(self.LEVEL) and (is_first or not before.strip() or before.startswith("#"))

    @staticmethod
    def _close(open_indents: list[int], indent: int) -> None:
        """Leave open the items that start at ``indent`` or before."""
        while open_indents and open_indents[-1] > indent:
            open_indents.pop()

    @staticmethod
    def _starts_table(line: str, before: str, following: deque[str]) -> bool:
        if not line.lstrip().startswith("|") or not before.strip() or before.lstrip().startswith("|"):
            return False
        rule = following[0].strip() if following else ""
        return rule.startswith("|") and "-" in rule and not rule.strip("|-: ")

    @staticmethod
    def _fence_of(opening: str) -> str:
        return opening[: len(opening) - len(opening.lstrip(opening[0]))]

    def _closes(self, line: str, fence: str, indent: int) -> bool:
        mark = line.strip()
        return mark.startswith(fence) and not mark.strip(fence[0]) and not line.startswith(" " * indent + self.LEVEL)

    def _is_stray(self, opening: str, indent: int, following: deque[str], unclosed: dict[str, int]) -> bool:
        """Whether the fence ``opening``, outside any item, is never closed. ``unclosed`` holds the shortest such fence
        of each kind, so a file full of them isn't searched for each."""
        fence = self._fence_of(opening)
        if len(fence) >= unclosed.get(fence[0], len(fence) + 1):
            return True
        if any(self._closes(line, fence, indent) for line in following):
            return False
        unclosed[fence[0]] = len(fence)
        return True

    def _stashed_code(self, opening: str, indent: int, following: deque[str], *, ends_before: int) -> str:
        """Take the code of the fence ``opening`` from ``following``: up to its closing one, or a line that stands
        before ``ends_before``. Returns what the parser puts it back for."""
        fence = self._fence_of(opening)
        code = []
        while following:
            line = following[0]
            is_closing = self._closes(line, fence, indent)
            if not is_closing and line[:ends_before].strip():
                break
            following.popleft()
            if is_closing:
                break
            code.append(f"{line[:indent].lstrip()}{line[indent:]}\n")
        return self._stash.store(f"<pre><code>{html.escape(''.join(code))}</code></pre>")


class _UntrustedTree(Treeprocessor):
    """Keeps the links and images ``UntrustedMarkdown`` allows, gives headings their ids, and marks where parts begin.

    Args:
        md: The instance that formats the file.
        path: Where the file is in its set.
        addresses: Its set.
        parts_of: What found the source's second-level headings; the tree is split when it has as many, two at least.
    """

    def __init__(
        self, md: Markdown, path: str, addresses: FileAddresses, *, parts_of: _InterruptingBlocks | None
    ) -> None:
        super().__init__(md)
        self._path = path
        self._addresses = addresses
        self._parts_of = parts_of
        self._mark = f"part-{secrets.token_hex(16)}"
        self._anchors: set[str] = set()
        self.part_headings: list[tuple[str, str]] = []

    @property
    def part_mark(self) -> str:
        """What stands in the HTML where a part begins. Nobody can write it into a file: it is new each time."""
        return f"<{self._mark}></{self._mark}>"

    def run(self, root: ElementTree.Element) -> None:
        self._name_headings(root)
        for element in list(root.iter()):
            if element.tag == "a":
                self._settle_link(element)
            elif element.tag == "img":
                self._settle_image(element)
        self._mark_parts(root)

    def _name_headings(self, root: ElementTree.Element) -> None:
        seen: Counter[str] = Counter()
        for element in root.iter():
            if element.tag not in ("h1", "h2", "h3", "h4", "h5", "h6"):
                continue
            slug = self._slug(self._text_of(element))
            anchor = f"{slug}-{seen[slug]}" if seen[slug] else slug
            seen[slug] += 1
            self._anchors.add(anchor)
            element.set("id", UntrustedMarkdown.HEADING_ID_PREFIX + anchor)

    def _settle_link(self, element: ElementTree.Element) -> None:
        attributes = self._link_attributes(self._address(element.get("href")))
        element.attrib.clear()
        if attributes is None:
            element.tag = "span"
        else:
            element.attrib.update(attributes)

    def _link_attributes(self, address: str | None) -> dict[str, str] | None:
        """``None`` for an address no link may have."""
        parsed = None if address is None else self._split(address)
        if address is None or parsed is None:
            return None
        if parsed.scheme:
            return {"href": address, "target": "_blank", "rel": "noopener noreferrer"}
        slug = self._slug(unquote(parsed.fragment))
        fragment = f"#{UntrustedMarkdown.HEADING_ID_PREFIX}{slug}"
        if not parsed.path:
            return {"href": fragment} if slug in self._anchors else None
        if (path := self._file(parsed.path)) is None:
            return None
        return {"href": self._addresses.page_url(path) + (fragment if slug else ""), "data-file": path}

    def _settle_image(self, element: ElementTree.Element) -> None:
        address, alt = self._address(element.get("src")), html.unescape(element.get("alt", ""))
        parsed = None if address is None else self._split(address)
        path = self._file(parsed.path) if parsed and not parsed.scheme and parsed.path else None
        source = None if path is None else self._addresses.image_url(path)
        element.attrib.clear()
        if source is None:
            element.tag, element.text = "span", alt
        else:
            element.attrib.update({"src": source, "alt": alt})

    @staticmethod
    def _address(written: str | None) -> str | None:
        """``written`` as a browser reads it; ``None`` when it holds what a browser drops or no address has."""
        address = html.unescape(written or "").strip()
        return None if not address or "\\" in address or re.search(r"[^\S ]|[\x00-\x1f\x7f]", address) else address

    @staticmethod
    def _split(address: str):
        """``address`` in parts, when it is ``http(s)``, a heading or a path in the set; else ``None``."""
        try:
            parsed = urlsplit(address)
            is_remote = parsed.scheme in ("http", "https") and bool(parsed.hostname)
        except ValueError:
            return None
        is_local = not parsed.scheme and not address.startswith("/") and not parsed.query
        return parsed if is_remote or is_local else None

    def _file(self, written: str) -> str | None:
        """The file of the set that ``written`` names from this file's folder, or from the top as the agent reads it."""
        path = unquote(written)
        candidates = (posixpath.normpath(posixpath.join(posixpath.dirname(self._path), path)), posixpath.normpath(path))
        return next((candidate for candidate in candidates if self._addresses.has(candidate)), None)

    def _mark_parts(self, root: ElementTree.Element) -> None:
        count = len(self._parts_of.part_starts) if self._parts_of else 0
        if count < 2 or len(root.findall("h2")) != count:
            return
        for index, element in enumerate(root):
            if element.tag == "h2":
                self.part_headings.append((self._text_of(element), element.get("id", "")))
                root[index] = ElementTree.Element(self._mark)

    @staticmethod
    def _text_of(element: ElementTree.Element) -> str:
        return html.unescape("".join(element.itertext())).strip()

    @staticmethod
    def _slug(text: str) -> str:
        """The anchor GitHub and GitLab give a heading of this ``text``."""
        return re.sub(r"[^\w\- ]", "", text.strip().lower()).replace(" ", "-")
