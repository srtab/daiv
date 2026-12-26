"""Fills a plugin's ``userConfig`` references, ``${user_config.<option>}``, in the text and the MCP servers DAIV loads
from it."""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Mapping

    type OptionValues = Mapping[str, str | list[str]]

VARIABLE = re.compile(r"\$\{(?:(CLAUDE_PLUGIN_ROOT)|user_config\.([A-Za-z_][A-Za-z0-9_]*))\}")


class UnsetOptionError(Exception):
    """An MCP server uses an option that has no value."""


class UserConfig:
    """The options one plugin declares, with its owner's values.

    Args:
        options: The manifest's ``userConfig``, by option.
        values: What the owner entered, by option. One that is missing takes its default.
    """

    def __init__(self, options: Mapping[str, Mapping[str, Any]], values: OptionValues | None = None) -> None:
        self.options = options
        self.values = values or {}

    def text(self, key: str) -> str | None:
        """What stands for the option ``key`` in text a model reads; ``None`` when the plugin declares no such option.

        A sensitive option is named, and its value never given.
        """
        if (option := self.options.get(key)) is None:
            return None
        if option.get("sensitive"):
            return f"[sensitive option '{key}': not shown]"
        return self._as_text(self._value(key))

    def connection_text(self, key: str) -> str:
        """The value of the option ``key``, a sensitive one's included: only for the request to an MCP server.

        Raises :class:`UnsetOptionError` when it has none.
        """
        if (value := self._value(key)) is None:
            raise UnsetOptionError(key)
        return self._as_text(value)

    @property
    def missing(self) -> list[str]:
        """The required options that have no value."""
        return [key for key, option in self.options.items() if option.get("required") and not self.has_value(key)]

    def is_sensitive(self, key: str) -> bool:
        return bool(self.options[key].get("sensitive"))

    def has_value(self, key: str) -> bool:
        return self._value(key) is not None

    def entered(self, key: str) -> str:
        """What the owner entered for ``key``, as they typed it."""
        value = self.values.get(key, "")
        return "\n".join(value) if isinstance(value, list) else value

    def default_text(self, key: str) -> str:
        return self._as_text(self.options[key].get("default"))

    def title(self, key: str) -> str:
        return self.options[key]["title"].strip() or key

    def _value(self, key: str) -> Any:
        if key not in self.options:
            return None
        return self.values.get(key, self.options[key].get("default"))

    @classmethod
    def _as_text(cls, value: Any) -> str:
        """``value`` as Claude Code, which runs on JavaScript, writes it."""
        match value:
            case None:
                return ""
            case bool():
                return str(value).lower()
            case float() if value.is_integer():
                return str(int(value))
            case list():
                return ",".join(value)
        return str(value)
