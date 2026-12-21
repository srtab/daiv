from __future__ import annotations

from core.templatetags.icon_tags import icon

TRANSCRIPT_ICONS = frozenset({
    "agent",
    "arrow-down-tray",
    "arrow-top-right-on-square",
    "beaker",
    "browser",
    "chat-bubble",
    "command-line",
    "document-magnifying-glass",
    "document-plus",
    "document-text",
    "folder",
    "github",
    "gitlab",
    "jira",
    "light-bulb",
    "link",
    "magnifying-glass",
    "paper-clip",
    "pencil",
    "photo",
    "puzzle-piece",
    "sentry",
    "share",
    "squares-plus",
    "web-fetch",
    "web-search",
})


def transcript_icons() -> dict[str, str]:
    """Each icon the transcript JS and the details panel's references draw, rendered by ``{% icon %}`` at the size of a
    step row."""
    return {name: icon(name, "h-3.5 w-3.5") for name in sorted(TRANSCRIPT_ICONS)}
