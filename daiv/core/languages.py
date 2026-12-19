"""The languages DAIV ships, named the way their own readers write them.

``settings.LANGUAGES`` lists the shipped codes; its labels are translated, so they never name a language in a
select. Both language fields take their choices from :func:`language_choices`, and their migrations hold its
import path, so it must not move.
"""

from __future__ import annotations

from typing import Any

from django import forms
from django.conf import settings
from django.utils.translation import get_language, get_language_info

OWN_NAMES: dict[str, str] = {"en": "English", "pt": "Português (Portugal)"}


def shipped_codes() -> list[str]:
    return [code for code, _label in settings.LANGUAGES]


def is_shipped(code: str | None) -> bool:
    return bool(code) and code in shipped_codes()


def own_name(code: str) -> str:
    """``code``'s name in its own language, from DAIV's list, else Django's."""
    return OWN_NAMES.get(code) or get_language_info(code)["name_local"]


def language_choices() -> list[tuple[str, str]]:
    """``(code, own name)`` for each shipped language: English first, then by own name."""
    return sorted(
        ((code, own_name(code)) for code in shipped_codes()),
        key=lambda choice: (choice[0] != settings.LANGUAGE_CODE, choice[1].casefold()),
    )


class LanguageSelect(forms.Select):
    """A select whose options written in another language than the page carry that language's ``lang``."""

    def create_option(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        option = super().create_option(*args, **kwargs)
        if option["value"] and option["value"] != get_language():
            option["attrs"]["lang"] = option["value"]
        return option
