"""Fills a plugin's ``userConfig`` references, ``${user_config.<option>}``, in the text DAIV loads from it."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Mapping


class UserConfig:
    """The options one plugin declares.

    Args:
        options: The manifest's ``userConfig``, by option.
    """

    def __init__(self, options: Mapping[str, Mapping[str, Any]]) -> None:
        self._options = options

    def text(self, key: str) -> str | None:
        """What stands for the option ``key`` in text a model reads; ``None`` when the plugin declares no such option.

        A sensitive option is named, and its value never given.
        """
        if (option := self._options.get(key)) is None:
            return None
        if option.get("sensitive"):
            return f"[sensitive option '{key}': not shown]"
        return self._as_text(option.get("default"))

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
