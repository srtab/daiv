from __future__ import annotations

from urllib.parse import urlsplit

from django import template
from django.contrib.sites.models import Site
from django.utils.safestring import mark_safe

import markdown
import nh3

register = template.Library()

_md = markdown.Markdown(extensions=["fenced_code", "tables", "nl2br"])

# Browsers drop tabs and newlines from a URL and read a backslash as a slash.
_URL_PREPROCESS = str.maketrans({"\t": None, "\n": None, "\r": None, "\\": "/"})
_URL_EDGE_CHARS = "".join(chr(c) for c in range(0x21))


def _keep_src_on_origin(tag: str, attribute: str, value: str) -> str | None:
    """Drop a ``src`` on another origin: agent-written markdown would make every viewer's browser fetch it."""
    if attribute != "src":
        return value
    try:
        url = urlsplit(value.translate(_URL_PREPROCESS).strip(_URL_EDGE_CHARS))
    except ValueError:
        return None
    if not url.scheme and not url.netloc:
        return value
    on_own_host = url.netloc.lower() == Site.objects.get_current().domain.lower()
    return value if url.scheme in {"http", "https"} and on_own_host else None


@register.filter(name="render_markdown")
def render_markdown(value: str) -> str:
    """Convert a markdown string to HTML."""
    if not value:
        return ""
    _md.reset()
    html = _md.convert(value)
    return mark_safe(nh3.clean(html, attribute_filter=_keep_src_on_origin))  # noqa: S308 -- nh3.clean() sanitizes the HTML
