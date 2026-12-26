"""The plugins a run uses: who gets them, where they are in its workspace, and how their text is filled."""

from __future__ import annotations

import re
from dataclasses import dataclass
from functools import cached_property
from typing import Self

from plugins.manifest import Manifest  # noqa: TC001
from plugins.models import Plugin
from plugins.user_config import UserConfig

PLUGINS_PATH = "/workspace/plugins"


@dataclass(frozen=True)
class RunPlugin:
    """One plugin of a run's set, at the version that was active when the run started."""

    name: str
    archive_digest: str
    manifest: Manifest
    is_default: bool = True

    _VARIABLE = re.compile(r"\$\{(?:(CLAUDE_PLUGIN_ROOT)|user_config\.([A-Za-z_][A-Za-z0-9_]*))\}")

    @classmethod
    def for_user(cls, user_id: int | None) -> tuple[Self, ...]:
        """The plugins a run ``user_id`` acts for may load, ``None`` for nobody (:meth:`PluginQuerySet.pool_for`). The
        run's switches choose among them, from those that are ``is_default``."""
        return tuple(
            cls(plugin.name, version.archive_digest, version.manifest, plugin.is_default)
            for plugin in Plugin.objects.pool_for(user_id)
            if (version := plugin.active_version) is not None
        )

    @property
    def root(self) -> str:
        return f"{PLUGINS_PATH}/{self.name}"

    @cached_property
    def _user_config(self) -> UserConfig:
        return UserConfig(self.manifest.options)

    def fill(self, text: str) -> str:
        """``text`` with ``${CLAUDE_PLUGIN_ROOT}`` and the plugin's ``${user_config.*}`` filled, in one pass, so what a
        value holds is never filled in turn. Every other variable stays as written."""
        return self._VARIABLE.sub(self._value, text)

    def _value(self, variable: re.Match[str]) -> str:
        if variable[1]:
            return self.root
        value = self._user_config.text(variable[2])
        return variable[0] if value is None else value
