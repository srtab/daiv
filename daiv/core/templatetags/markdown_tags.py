from __future__ import annotations

from urllib.parse import urlsplit

from django import template
from django.utils.safestring import mark_safe

import markdown
import nh3

from core.utils import build_absolute_url

register = template.Library()

_md = markdown.Markdown(extensions=["fenced_code", "tables", "nl2br"])

# Browsers drop tabs and newlines from a URL and read a backslash as a slash.
_URL_PREPROCESS = str.maketrans({"\t": None, "\n": None, "\r": None, "\\": "/"})
_URL_EDGE_CHARS = "".join(chr(c) for c in range(0x21))


def _keep_src_on_origin(tag: str, attribute: str, value: str) -> str | None:
    """Drop a ``src`` on another origin: agent-written markdown would make every viewer's browser fetch it."""
    if attribute != "src":
        return value
    url = urlsplit(value.translate(_URL_PREPROCESS).strip(_URL_EDGE_CHARS))
    if not url.scheme and not url.netloc:
        return value
    own = urlsplit(build_absolute_url("/"))
    return value if (url.scheme, url.netloc.lower()) == (own.scheme, own.netloc.lower()) else None


@register.filter(name="render_markdown")
def render_markdown(value: str) -> str:
    """Convert a markdown string to HTML."""
    if not value:
        return ""
    _md.reset()
    html = _md.convert(value)
    return mark_safe(nh3.clean(html, attribute_filter=_keep_src_on_origin))  # noqa: S308 -- nh3.clean() sanitizes the HTML
