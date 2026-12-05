import posixpath
import re
import struct
from pathlib import Path
from typing import TYPE_CHECKING, override
from urllib.parse import urljoin, urlsplit

from django.templatetags.static import static

from markdown import Markdown
from markdown.extensions import Extension
from markdown.treeprocessors import Treeprocessor

if TYPE_CHECKING:
    from xml.etree.ElementTree import Element

_EXTENSIONS = ["fenced_code", "tables", "toc", "footnotes", "attr_list", "md_in_html"]
_CODEHILITE = {"codehilite": {"css_class": "codehilite", "guess_lang": False}}
_JPEG_SOF = frozenset(range(0xC0, 0xD0)) - {0xC4, 0xC8, 0xCC}
_SVG_TAG = re.compile(rb"<svg\b[^>]*>")
_SVG_ATTRIBUTE = re.compile(rb'\s([\w:-]+)\s*=\s*["\']([^"\']*)["\']')

STATIC_DIR = Path(__file__).parent / "static"


def static_path(slug: str, src: str) -> str:
    """The static-files path of `src` inside the post's folder, with `.` and `..` resolved.

    Raises:
        ValueError: when `src` leads outside `blog/<slug>/`.
    """
    folder = f"blog/{slug}/"
    path = posixpath.normpath(folder + src)
    if not path.startswith(folder):
        raise ValueError(f"the image {src!r} points outside the post's folder {folder}")
    return path


def _in_post_folder(src: str) -> bool:
    return bool(src) and not urlsplit(src).scheme and not src.startswith(("/", "#"))


def image_size(path: Path) -> tuple[int, int] | None:
    """The intrinsic width and height of a PNG, GIF, JPEG, WebP or SVG file; `None` when it is missing or unreadable."""
    try:
        data = path.read_bytes()
    except OSError:
        return None
    if path.suffix.lower() == ".svg":
        return _svg_size(data)
    if data.startswith(b"\x89PNG\r\n\x1a\n") and len(data) >= 24:
        return struct.unpack(">II", data[16:24])
    if data[:6] in (b"GIF87a", b"GIF89a") and len(data) >= 10:
        return struct.unpack("<HH", data[6:10])
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP" and len(data) >= 30:
        return _webp_size(data)
    if data.startswith(b"\xff\xd8"):
        return _jpeg_size(data)
    return None


def _webp_size(data: bytes) -> tuple[int, int] | None:
    match data[12:16]:
        case b"VP8 ":
            width, height = struct.unpack("<HH", data[26:30])
            return width & 0x3FFF, height & 0x3FFF
        case b"VP8L":
            bits = int.from_bytes(data[21:25], "little")
            return (bits & 0x3FFF) + 1, (bits >> 14 & 0x3FFF) + 1
        case b"VP8X":
            return int.from_bytes(data[24:27], "little") + 1, int.from_bytes(data[27:30], "little") + 1
    return None


def _jpeg_size(data: bytes) -> tuple[int, int] | None:
    offset = 2
    while offset + 9 <= len(data) and data[offset] == 0xFF:
        marker = data[offset + 1]
        if marker == 0xFF:
            offset += 1
        elif marker in _JPEG_SOF:
            height, width = struct.unpack(">HH", data[offset + 5 : offset + 9])
            return width, height
        else:
            offset += 2 + struct.unpack(">H", data[offset + 2 : offset + 4])[0]
    return None


def _svg_size(data: bytes) -> tuple[int, int] | None:
    tag = _SVG_TAG.search(data)
    if tag is None:
        return None
    try:
        attributes = {name.decode(): value.decode() for name, value in _SVG_ATTRIBUTE.findall(tag[0])}
        if "width" in attributes and "height" in attributes:
            width, height = attributes["width"], attributes["height"]
        else:
            _, _, width, height = attributes.get("viewBox", "").replace(",", " ").split()
        return round(float(width.removesuffix("px"))), round(float(height.removesuffix("px")))
    except ValueError:
        return None


class _ImageAttributes(Treeprocessor):
    """Gives each image its file's intrinsic size, so the page reserves its space, and lazy-loads all but the first."""

    def __init__(self, md: Markdown, *, slug: str):
        super().__init__(md)
        self.slug = slug

    @override
    def run(self, root: Element) -> None:
        for index, img in enumerate(root.iter("img")):
            src = img.get("src", "")
            if _in_post_folder(src) and "width" not in img.attrib:
                size = image_size(STATIC_DIR / static_path(self.slug, src))
                if size is not None:
                    img.set("width", str(size[0]))
                    img.set("height", str(size[1]))
            if index > 0:
                img.set("loading", img.get("loading", "lazy"))


class _UrlRewriter(Treeprocessor):
    def __init__(self, md: Markdown, *, slug: str, base_url: str | None):
        super().__init__(md)
        self.slug = slug
        self.base_url = base_url

    @override
    def run(self, root: Element) -> None:
        for img in root.iter("img"):
            src = img.get("src", "")
            if _in_post_folder(src):
                img.set("src", static(static_path(self.slug, src)))
        if self.base_url is None:
            return
        for tag, attr in (("img", "src"), ("a", "href")):
            for element in root.iter(tag):
                url = element.get(attr, "")
                if url and not url.startswith("#") and not urlsplit(url).scheme:
                    element.set(attr, urljoin(self.base_url, url))


class _UrlExtension(Extension):
    def __init__(self, *, slug: str, base_url: str | None):
        super().__init__()
        self.slug = slug
        self.base_url = base_url

    @override
    def extendMarkdown(self, md: Markdown) -> None:
        md.treeprocessors.register(_ImageAttributes(md, slug=self.slug), "blog_images", 2)
        md.treeprocessors.register(_UrlRewriter(md, slug=self.slug, base_url=self.base_url), "blog_urls", 1)


def render_body(text: str, *, slug: str, base_url: str) -> tuple[str, str]:
    """Render a post body twice: highlighted for the page, and for the feed with every URL resolved against
    `base_url`, the post's canonical URL.

    Raises:
        ValueError: when an image points outside the post's folder or is missing from the static manifest.
    """
    page = Markdown(
        extensions=[*_EXTENSIONS, "codehilite", _UrlExtension(slug=slug, base_url=None)], extension_configs=_CODEHILITE
    )
    feed = Markdown(extensions=[*_EXTENSIONS, _UrlExtension(slug=slug, base_url=base_url)])
    return page.convert(text), feed.convert(text)
