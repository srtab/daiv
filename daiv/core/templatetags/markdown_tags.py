from __future__ import annotations

from django import template
from django.contrib.sites.models import Site
from django.utils.http import url_has_allowed_host_and_scheme
from django.utils.safestring import mark_safe

import markdown
import nh3

register = template.Library()

_md = markdown.Markdown(extensions=["fenced_code", "tables", "nl2br"])


def _keep_src_on_origin(tag: str, attribute: str, value: str) -> str | None:
    """Drop a ``src`` on another origin: agent-written markdown would make every viewer's browser fetch it."""
    if attribute != "src":
        return value
    own_host = Site.objects.get_current().domain
    return value if url_has_allowed_host_and_scheme(value, allowed_hosts={own_host}) else None


@register.filter(name="render_markdown")
def render_markdown(value: str) -> str:
    """Convert a markdown string to HTML."""
    if not value:
        return ""
    _md.reset()
    html = _md.convert(value)
    return mark_safe(nh3.clean(html, attribute_filter=_keep_src_on_origin))  # noqa: S308 -- nh3.clean() sanitizes the HTML
