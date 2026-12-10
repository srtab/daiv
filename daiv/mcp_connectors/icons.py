from __future__ import annotations

import re
from dataclasses import dataclass
from urllib.parse import urlsplit

OWN_ICON_RE = re.compile(r"^(?:https://|data:image/)", re.IGNORECASE)

BRAND_HOSTS = {
    "mcp.linear.app": "linear",
    "mcp.notion.com": "notion",
    "mcp.figma.com": "figma",
    "mcp.sentry.dev": "sentry",
    "mcp.atlassian.com": "atlassian",
    "api.githubcopilot.com": "github",
}

BRAND_NAME_PREFIXES = (
    ("linear", "linear"),
    ("notion", "notion"),
    ("figma", "figma"),
    ("grafana", "grafana"),
    ("postgres", "postgresql"),
    ("sentry", "sentry"),
    ("github", "github"),
    ("gitlab", "gitlab"),
    ("jira", "jira"),
    ("atlassian", "atlassian"),
)


@dataclass(frozen=True)
class ServerIcon:
    src: str = ""
    brand: str = ""
    letter: str = ""


def resolve_icon(*, name: str, url: str, own_icon: str = "") -> ServerIcon:
    if own_icon and OWN_ICON_RE.match(own_icon):
        return ServerIcon(src=own_icon)
    try:
        host = (urlsplit(url).hostname or "").lower()
    except ValueError:
        host = ""
    if brand := BRAND_HOSTS.get(host):
        return ServerIcon(brand=brand)
    for prefix, brand in BRAND_NAME_PREFIXES:
        if name.startswith(prefix):
            return ServerIcon(brand=brand)
    return ServerIcon(letter=name[:1].upper())
