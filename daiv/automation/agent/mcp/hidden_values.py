from __future__ import annotations

import re
from collections.abc import Mapping  # noqa: TC003
from dataclasses import dataclass, field
from functools import cached_property
from typing import Any
from urllib.parse import quote, quote_plus


@dataclass(frozen=True)
class HiddenValues:
    """The values filled into an MCP server's URL and headers, kept out of what logs, pages and the agent get.

    Args:
        shown_url: The URL with its references unfilled, the only one to show.
        secrets: What to write instead of each sensitive value, by value.
        plain: The same for the other values, which a tool's result may hold but an error may not.
    """

    shown_url: str
    secrets: Mapping[str, str] = field(repr=False)
    plain: Mapping[str, str] = field(default_factory=dict, repr=False)

    _URL = re.compile(r"https?://[^\s'\"<>]+")
    # Hiding a shorter value would garble every number or word that holds it.
    MIN_LENGTH = 6

    def in_error(self, message: str) -> str:
        """``message`` without the values. Any URL becomes the shown one, since a client may spell a value its own
        way inside the one it reports."""
        spellings = self._spellings(self.plain, self.MIN_LENGTH) | self._spellings(self.secrets, 1)
        return self._URL.sub(lambda _: self.shown_url, self._hide(message, spellings))

    def in_result(self, result: Any) -> Any:
        """A tool's ``result`` without the sensitive values, for a server that echoes what it was sent."""
        if not self._long_secrets:
            return result
        match result:
            case str():
                return self._hide(result, self._long_secrets)
            case dict():
                return {self.in_result(key): self.in_result(value) for key, value in result.items()}
            case list():
                return [self.in_result(item) for item in result]
            case tuple():
                return tuple(self.in_result(item) for item in result)
        return result

    @cached_property
    def _long_secrets(self) -> dict[str, str]:
        return self._spellings(self.secrets, self.MIN_LENGTH)

    @staticmethod
    def _spellings(references: Mapping[str, str], min_length: int) -> dict[str, str]:
        """Each way a URL or a header may write a value of at least ``min_length`` characters, with its reference."""
        return {
            spelling.lower(): reference
            for value, reference in references.items()
            if len(value) >= min_length
            for spelling in (value, quote(value), quote(value, safe=""), quote_plus(value))
        }

    @staticmethod
    def _hide(text: str, spellings: Mapping[str, str]) -> str:
        if not spellings:
            return text
        pattern = "|".join(re.escape(spelling) for spelling in sorted(spellings, key=len, reverse=True))
        # The host part of a URL comes back in lower case, whatever case the value has.
        return re.sub(pattern, lambda match: spellings.get(match[0].lower(), "…"), text, flags=re.IGNORECASE)
