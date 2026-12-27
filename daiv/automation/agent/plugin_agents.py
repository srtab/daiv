"""The agents a run's plugins add to its subagents, and what the names in their files stand for in DAIV.

A plugin's page reads the names too, so this module stays free of the LangChain stack.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING, NamedTuple

from plugins.agents import PluginAgent
from plugins.manifest import ManifestReader, PartKind

if TYPE_CHECKING:
    from collections.abc import Iterable, Sequence

    from deepagents.backends.protocol import BackendProtocol
    from langchain_core.tools import BaseTool
    from plugins.manifest import Part
    from plugins.runs import RunPlugin

    from automation.agent.workspace.plugin_roots import PluginRoots

logger = logging.getLogger("daiv.agent")


@dataclass(frozen=True)
class AgentModels:
    """The models Claude Code's aliases stand for.

    Args:
        default: The model ``daiv`` runs on.
        max: The site's max model.
        explore: The explore subagent's models, the first to try first.
    """

    default: str = ""
    max: str = ""
    explore: tuple[str, ...] = ()

    def specs(self, asked: str) -> tuple[str, ...]:
        """The models to try, in order, for an agent whose ``model`` is ``asked``. None for one that runs on the run's
        model, as ``inherit``, a full model id and no ``model`` do."""
        match asked.lower():
            case "sonnet":
                specs: tuple[str, ...] = (self.default,)
            case "opus" | "fable":
                specs = (self.max,)
            case "haiku":
                specs = self.explore
            case _:
                specs = ()
        return tuple(spec for spec in specs if spec)


class AgentTools:
    """The DAIV tools that an agent's ``tools`` and ``disallowedTools`` allow, whichever of them a run holds.

    ``disallowedTools`` wins over ``tools``. An MCP tool keeps its Claude Code name, which is DAIV's too for a plugin's
    server.
    """

    NAMES = {
        "Read": ("read_file", "ls"),
        "Write": ("write_file",),
        "Edit": ("edit_file",),
        "MultiEdit": ("edit_file",),
        "Glob": ("glob",),
        "Grep": ("grep",),
        "Bash": ("bash",),
        "WebSearch": ("web_search",),
        "WebFetch": ("web_fetch",),
        "TodoWrite": ("write_todos",),
    }
    EVERY_TOOL = "*"
    EVERY_MCP_TOOL = "mcp__*"
    MCP = "mcp__"
    PLUGIN_MCP = "mcp__plugin_"

    def __init__(self, agent: PluginAgent) -> None:
        named = agent.tools
        self.is_limited = named is not None and self.EVERY_TOOL not in named
        """Whether it gets only the tools it names, instead of every tool of the general-purpose subagent."""
        disallowed = {name: name.partition("(")[0].strip() for name in agent.disallowed_tools}
        self.withheld = self._mapped(disallowed.values())
        """The DAIV tools and the MCP entries that ``disallowedTools`` names."""
        unknown = [name for name in named or () if name != self.EVERY_TOOL and not self._names_a_tool(name)]
        self.unmapped = list(
            dict.fromkeys([*unknown, *(entry for entry, name in disallowed.items() if not self._mapped([name]))])
        )
        """The entries of either field that name no tool DAIV has."""
        mapped = self._mapped(name for name in named or () if name not in unknown)
        self.named = [name for name in mapped if not self._withholds(name.removesuffix("*"))]
        """The DAIV tools and the MCP entries that ``tools`` names, but for those withheld."""

    @classmethod
    def _mapped(cls, names: Iterable[str]) -> list[str]:
        mapped: list[str] = []
        for name in names:
            is_mcp = name.startswith(cls.PLUGIN_MCP) or name == cls.EVERY_MCP_TOOL
            mapped += [name] if is_mcp else cls.NAMES.get(name, ())
        return list(dict.fromkeys(mapped))

    @classmethod
    def _names_a_tool(cls, name: str) -> bool:
        """A server's name alone names none: ``tools`` takes one of its tools, or ``__*`` for all."""
        is_server = name.startswith(cls.PLUGIN_MCP) and "__" not in name.removeprefix(cls.PLUGIN_MCP)
        return not is_server and name != cls.EVERY_MCP_TOOL and bool(cls._mapped([name]))

    def allows(self, tool: str) -> bool:
        return not self._withholds(tool) and (not self.is_limited or self._names(tool))

    def only(self, tools: Iterable[BaseTool]) -> list[BaseTool]:
        return [tool for tool in tools if self.allows(tool.name)]

    def only_mcp(self, tools: Iterable[BaseTool]) -> list[BaseTool]:
        """The MCP ``tools`` it may use: those of the servers that aren't a plugin's have names of DAIV's own."""
        return [] if self.EVERY_MCP_TOOL in self.withheld else self.only(tools)

    def _names(self, tool: str) -> bool:
        return any(tool == name or (name.endswith("__*") and tool.startswith(name[:-1])) for name in self.named)

    def _withholds(self, tool: str) -> bool:
        """An MCP server's name alone withholds all its tools."""
        return any(
            tool == name
            or (name.endswith("*") and tool.startswith(name[:-1]))
            or (name.startswith(self.MCP) and tool.startswith(f"{name}__"))
            for name in self.withheld
        )


class PluginSubagent(NamedTuple):
    """One agent of a placed plugin."""

    plugin: RunPlugin
    part: Part

    @property
    def name(self) -> str:
        return self.part.name

    @property
    def description(self) -> str:
        """Its description on one line, as one entry of the list the model picks from."""
        return " ".join(self.part.description.split())

    @property
    def line(self) -> str:
        return f"- {self.name}: {self.description}"

    @property
    def path(self) -> str:
        return f"{self.plugin.root}/{self.part.path}"

    @property
    def agent(self) -> PluginAgent:
        return self.part.agent or PluginAgent()

    def prompt(self, content: bytes) -> str:
        """The system prompt in its file's ``content``, with the plugin's variables filled."""
        text = content.decode("utf-8-sig", errors="replace")
        return self.plugin.fill(ManifestReader.body(text).strip())


class PluginSubagents:
    """The plugin subagents of one run, by their full name, ``<plugin>:<name>``.

    They come from the run's own plugins and never enter the thread's state, so a later run, whoever acts in it, starts
    without them.
    """

    def __init__(self, plugins: Iterable[RunPlugin] = ()) -> None:
        self._subagents = [
            PluginSubagent(plugin, part) for plugin in plugins for part in plugin.manifest.of_kind(PartKind.AGENT)
        ]

    @classmethod
    def of(cls, roots: PluginRoots) -> PluginSubagents:
        return cls(roots.placed)

    @property
    def names(self) -> frozenset[str]:
        return frozenset(subagent.name for subagent in self._subagents)

    @property
    def lines(self) -> list[str]:
        """What the ``task`` tool says of each."""
        return [subagent.line for subagent in self._subagents]

    async def aload(self, backend: BackendProtocol) -> Sequence[tuple[PluginSubagent, str]]:
        """Each with its system prompt, but for one whose file can't be read."""
        if not self._subagents:
            return []
        try:
            responses = await backend.adownload_files([subagent.path for subagent in self._subagents])
        except Exception:
            # Safe to continue: the run has its plugins' other parts.
            logger.exception("Could not read the run's plugin subagents; leaving them out")
            return []
        loaded: list[tuple[PluginSubagent, str]] = []
        for subagent, response in zip(self._subagents, responses, strict=True):
            if response.error or response.content is None:
                # Safe to continue: the run has the plugin's other parts.
                logger.error(
                    "Left out the plugin subagent %r: could not read its file: %s", subagent.name, response.error
                )
            else:
                loaded.append((subagent, subagent.prompt(response.content)))
        return loaded
