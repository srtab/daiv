"""The skills and commands a run's plugins add to its other skills."""

from __future__ import annotations

from pathlib import PurePosixPath
from typing import TYPE_CHECKING, NamedTuple

from deepagents.middleware.skills import SkillMetadata
from plugins.manifest import PartKind

from automation.agent.utils import extract_body_from_frontmatter

if TYPE_CHECKING:
    from collections.abc import Iterable, Sequence

    from deepagents.backends.protocol import BackendProtocol
    from plugins.manifest import Part
    from plugins.runs import RunPlugin

    from automation.agent.workspace.plugin_roots import PluginRoots


class PluginSkill(NamedTuple):
    """One skill or command of a placed plugin."""

    plugin: RunPlugin
    part: Part

    @property
    def path(self) -> str:
        """Its file; empty for a command whose text is in ``plugin.json``."""
        return f"{self.plugin.root}/{self.part.path}" if self.part.path else ""

    @property
    def root(self) -> str:
        """What the relative paths in its text resolve under."""
        return str(PurePosixPath(self.path).parent) if self.part.kind == PartKind.SKILL else self.plugin.root

    @property
    def metadata(self) -> SkillMetadata:
        return SkillMetadata(
            path=self.path,
            name=self.part.name,
            description=self.part.description,
            license=None,
            compatibility=None,
            metadata={},
            allowed_tools=[],
        )

    async def aload(self, backend: BackendProtocol) -> tuple[str, str | None]:
        """Its text, with the plugin's variables filled, and why it could not be read."""
        text = self.part.content
        if self.path:
            (response,) = await backend.adownload_files([self.path])
            if response.error or response.content is None:
                return "", response.error or "the file could not be read"
            text = response.content.decode("utf-8-sig", errors="replace")
        return self.plugin.fill(extract_body_from_frontmatter(text.strip())), None


class PluginSkills:
    """The plugin skills of one run, by their full name, ``<plugin>:<name>``.

    They come from the run's own plugins and never enter the thread's state, so a later run, whoever acts in it, starts
    without them.
    """

    def __init__(self, plugins: Iterable[RunPlugin] = (), *, unplaced: Iterable[RunPlugin] = ()) -> None:
        self._skills = {
            part.name: PluginSkill(plugin, part)
            for plugin in plugins
            for part in plugin.manifest.parts
            if part.kind in (PartKind.SKILL, PartKind.COMMAND)
        }
        self.warnings = [
            f"The plugin '{plugin.name}' could not be loaded; its skills and commands are missing from this run"
            for plugin in unplaced
        ]

    @classmethod
    def of(cls, roots: PluginRoots) -> PluginSkills:
        return cls(roots.placed, unplaced=roots.unplaced)

    def __bool__(self) -> bool:
        return bool(self._skills)

    def get(self, name: str) -> PluginSkill | None:
        return self._skills.get(name)

    @property
    def has_unlisted(self) -> bool:
        return any(skill.part.hidden_from_model for skill in self._skills.values())

    def listed_with(self, others: Sequence[SkillMetadata]) -> list[SkillMetadata]:
        """The skills the model is told of: ``others``, but for one a plugin's skill takes the name of, then the
        plugins' that don't set ``disable-model-invocation``."""
        return [
            *(skill for skill in others if skill["name"] not in self._skills),
            *(skill.metadata for skill in self._skills.values() if not skill.part.hidden_from_model),
        ]
