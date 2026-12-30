"""The plugins a run uses: who gets them, where they are in its workspace, and how their text is filled."""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Self

from core.model_choice import EMPTY_CHOICE, ModelChoice
from plugins.manifest import Manifest, ManifestReader
from plugins.models import Plugin
from plugins.user_config import VARIABLE, UserConfig

if TYPE_CHECKING:
    import re
    from collections.abc import Mapping

    from plugins.manifest import Part

PLUGINS_PATH = "/workspace/plugins"


@dataclass(frozen=True)
class RunPlugin:
    """One plugin of a run's set, at the version that was active when the run started, with its owner's option
    values and the ``models`` set on its skills' pages, by the skill's name without the plugin's. ``is_personal`` says
    that it is one person's, not the site's."""

    name: str
    archive_digest: str
    manifest: Manifest
    is_default: bool = True
    config: UserConfig = field(default_factory=lambda: UserConfig({}), repr=False, compare=False)
    plugin_id: int | None = None
    models: Mapping[str, ModelChoice] = field(default_factory=dict)
    is_personal: bool = False

    @classmethod
    def for_user(cls, user_id: int | None) -> tuple[Self, ...]:
        """The plugins a run ``user_id`` acts for may load, ``None`` for nobody (:meth:`PluginQuerySet.pool_for`). The
        run's switches choose among them, from those that are ``is_default``."""
        pool = Plugin.objects.pool_for(user_id).prefetch_related("skill_models")
        return tuple(
            replace(cls.of(plugin), models={row.name: row.choice for row in plugin.skill_models.all()})
            for plugin in pool
            if plugin.active_version is not None
        )

    @classmethod
    def of(cls, plugin: Plugin) -> Self:
        """``plugin`` without its skills' models, which take a query."""
        version = plugin.active_version
        return cls(
            plugin.name,
            version.archive_digest,
            version.manifest,
            plugin.is_default,
            plugin.user_config,
            plugin.pk,
            is_personal=plugin.user_id is not None,
        )

    def chosen(self, part: Part) -> ModelChoice:
        """The model and thinking level set on the page of its skill or command ``part``."""
        return self.models.get(part.short_name, EMPTY_CHOICE)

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
