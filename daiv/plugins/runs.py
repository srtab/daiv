"""The plugins a run uses: who gets them, where they are in its workspace, and how their text is filled."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Self

from plugins.manifest import Manifest, ManifestReader
from plugins.models import Plugin
from plugins.user_config import VARIABLE, UserConfig

if TYPE_CHECKING:
    import re

PLUGINS_PATH = "/workspace/plugins"


@dataclass(frozen=True)
class RunPlugin:
    """One plugin of a run's set, at the version that was active when the run started, with its owner's option
    values."""

    name: str
    archive_digest: str
    manifest: Manifest
    is_default: bool = True
    config: UserConfig = field(default_factory=lambda: UserConfig({}), repr=False, compare=False)
    plugin_id: int | None = None

    @classmethod
    def for_user(cls, user_id: int | None) -> tuple[Self, ...]:
        """The plugins a run ``user_id`` acts for may load, ``None`` for nobody (:meth:`PluginQuerySet.pool_for`). The
        run's switches choose among them, from those that are ``is_default``."""
        return tuple(cls.of(plugin) for plugin in Plugin.objects.pool_for(user_id) if plugin.active_version is not None)

    @classmethod
    def of(cls, plugin: Plugin) -> Self:
        version = plugin.active_version
        return cls(
            plugin.name, version.archive_digest, version.manifest, plugin.is_default, plugin.user_config, plugin.pk
        )

    @property
    def root(self) -> str:
        return f"{PLUGINS_PATH}/{self.name}"

    def body(self, text: str) -> str:
        """The body of a part's file, whose content is ``text``, filled as :meth:`fill` does."""
        return self.fill(ManifestReader.body(text).strip())

    def fill(self, text: str) -> str:
        """``text`` with ``${CLAUDE_PLUGIN_ROOT}`` and the plugin's ``${user_config.*}`` filled, in one pass, so what a
        value holds is never filled in turn. Every other variable stays as written."""
        return VARIABLE.sub(self._text, text)

    def fill_connection(self, text: str) -> str:
        """An MCP server's URL or header, filled as :meth:`fill` does but with sensitive values too. Only the request to
        that server may hold what it returns.

        Raises :class:`plugins.user_config.UnsetOptionError` when it uses an option without a value.
        """
        return VARIABLE.sub(self._connection_text, text)

    def _text(self, variable: re.Match[str]) -> str:
        if variable[1]:
            return self.root
        value = self.config.text(variable[2])
        return variable[0] if value is None else value

    def _connection_text(self, variable: re.Match[str]) -> str:
        return self.root if variable[1] else self.config.connection_text(variable[2])
