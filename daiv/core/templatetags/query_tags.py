from __future__ import annotations

from typing import TYPE_CHECKING

from django import template

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping

register = template.Library()


@register.filter
def query_param(key: str, value: str | None = None) -> dict[str, str | None]:
    """Return ``{key: value}`` for ``{% querystring %}``, whose keyword names can't come from a variable."""
    return {key: value}


@register.filter
def emptied_with(clears: Mapping[str, Iterable[str]] | None, key: str) -> dict[str, None]:
    """The params a pick of filter ``key`` empties, for ``{% querystring %}``; ``clears`` holds them by key."""
    return dict.fromkeys((clears or {}).get(key, ()))


@register.filter
def option_label(options: Iterable[tuple[str, str]], value: str) -> str:
    """The label ``(value, label)`` pairs give ``value``, or ``value`` itself when none matches."""
    return next((label for option, label in options if option == value), value)
