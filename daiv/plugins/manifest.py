"""Reads what a plugin adds, from its ``plugin.json`` and Claude Code's default directories.

A plugin's format is Claude Code's: https://code.claude.com/docs/en/plugins/manifest-reference. A problem in
``plugin.json`` refuses the plugin; a problem in one part's file skips that part.
"""

from __future__ import annotations

import hashlib
import json
import math
import posixpath
import re
import unicodedata
from collections.abc import Mapping  # noqa: TC003
from dataclasses import asdict, dataclass, field
from enum import StrEnum
from functools import cached_property
from typing import TYPE_CHECKING, Any, NamedTuple, Self
from urllib.parse import urlsplit

from django.utils.translation import gettext_lazy as _
from django.utils.translation import pgettext_lazy

import yaml

from plugins.agents import PluginAgent
from plugins.conf import settings
from plugins.mcp_servers import PluginMcpServer
from plugins.reasons import Code, PartSkippedError, PluginRefusedError, Reason

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Iterator

    from django.utils.functional import _StrPromise

    from plugins.sources import PluginFile

MANIFEST_PATH = ".claude-plugin/plugin.json"
PLUGIN_NAME_MAX_LENGTH = 128
# Claude Code's limit for one entry of the list its model reads.
DESCRIPTION_MAX_LENGTH = 1536
CHARACTERS_PER_TOKEN = 4


class PartKind(StrEnum):
    SKILL = "skill"
    COMMAND = "command"
    AGENT = "agent"
    HOOKS = "hooks"
    MCP_SERVER = "mcp_server"
    LSP_SERVER = "lsp_server"
    OUTPUT_STYLES = "output_styles"
    THEMES = "themes"
    MONITORS = "monitors"
    WORKFLOWS = "workflows"
    CHANNEL = "channel"
    BIN = "bin"

    @property
    def label(self) -> _StrPromise | str:
        return _KIND_LABELS[self]

    @property
    def is_prompt(self) -> bool:
        """Whether a run loads such a part by name."""
        return self in (PartKind.SKILL, PartKind.COMMAND)


_KIND_LABELS = {
    PartKind.SKILL: _("Skill"),
    PartKind.COMMAND: _("Command"),
    PartKind.AGENT: _("Agent"),
    PartKind.HOOKS: _("Hooks"),
    PartKind.MCP_SERVER: _("MCP server"),
    PartKind.LSP_SERVER: _("LSP server"),
    PartKind.OUTPUT_STYLES: _("Output styles"),
    PartKind.THEMES: pgettext_lazy("plugin part", "Themes"),
    PartKind.MONITORS: pgettext_lazy("plugin part", "Monitors"),
    PartKind.WORKFLOWS: pgettext_lazy("plugin part", "Workflows"),
    PartKind.CHANNEL: pgettext_lazy("plugin part", "Channel"),
    PartKind.BIN: _("Executables"),
}


@dataclass(frozen=True)
class Part:
    """A skill, a command, an agent or an MCP server the plugin adds.

    Args:
        name: Its full name, ``<plugin>:<name>``; an MCP server's is the name the plugin gives it.
        path: Its file in the plugin; empty for a command whose text is in ``plugin.json``.
        content: That text.
        hidden_from_model: Its frontmatter sets ``disable-model-invocation: true``.
        hidden_from_people: Its frontmatter sets ``user-invocable: false``.
        server: How to reach it, for an MCP server.
        agent: The model and the tools it asks for, for an agent.
    """

    kind: PartKind
    name: str
    path: str = ""
    description: str = ""
    content: str = ""
    hidden_from_model: bool = False
    hidden_from_people: bool = False
    server: PluginMcpServer | None = None
    agent: PluginAgent | None = None

    @property
    def short_name(self) -> str:
        """A skill's, a command's or an agent's name without the plugin's, such as ``env:promote``."""
        return self.name.partition(":")[2]

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> Self:
        fields: dict[str, Any] = {**data, "kind": PartKind(data["kind"])}
        if "server" in data:
            fields["server"] = PluginMcpServer(**data["server"])
        if "agent" in data:
            fields["agent"] = PluginAgent.from_dict(data["agent"])
        return cls(**fields)

    def as_dict(self) -> dict[str, Any]:
        data = {**asdict(self), "kind": self.kind.value}
        # A part without one leaves the key out: with it, every manifest stored before would change its digest.
        for name in ("server", "agent"):
            if data[name] is None:
                del data[name]
        return data


@dataclass(frozen=True)
class SkippedPart:
    kind: PartKind
    path: str
    reason: Reason
    name: str = ""

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> Self:
        return cls(PartKind(data["kind"]), data["path"], Reason.from_dict(data["reason"]), data["name"])

    def as_dict(self) -> dict[str, Any]:
        return {"kind": self.kind.value, "path": self.path, "reason": self.reason.as_dict(), "name": self.name}


@dataclass(frozen=True)
class Manifest:
    """One version's effective manifest: the only description of a plugin that pages and runs read."""

    name: str
    version: str = ""
    description: str = ""
    author: str = ""
    homepage: str = ""
    parts: tuple[Part, ...] = ()
    skipped: tuple[SkippedPart, ...] = ()
    options: Mapping[str, Mapping[str, Any]] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> Self:
        fields: dict[str, Any] = {
            **data,
            "parts": tuple(Part.from_dict(part) for part in data["parts"]),
            "skipped": tuple(SkippedPart.from_dict(part) for part in data["skipped"]),
        }
        return cls(**fields)

    def as_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "version": self.version,
            "description": self.description,
            "author": self.author,
            "homepage": self.homepage,
            "parts": [part.as_dict() for part in self.parts],
            "skipped": [part.as_dict() for part in self.skipped],
            "options": {key: dict(option) for key, option in self.options.items()},
        }

    @cached_property
    def digest(self) -> str:
        text = json.dumps(self.as_dict(), sort_keys=True, separators=(",", ":"), ensure_ascii=True)
        return hashlib.sha384(text.encode()).hexdigest()

    def label(self, commit: str) -> str:
        return self.version or commit[:12]

    def of_kind(self, kind: PartKind) -> list[Part]:
        return [part for part in self.parts if part.kind == kind]

    @property
    def prompts(self) -> list[Part]:
        """The parts a run loads by name: skills and commands."""
        return [part for part in self.parts if part.kind.is_prompt]

    def prompt(self, short_name: str) -> Part | None:
        """The skill or command of that name: an agent may share it."""
        return next((part for part in self.prompts if part.short_name == short_name), None)

    @property
    def servers(self) -> dict[str, PluginMcpServer]:
        """The MCP servers, by the name the plugin gives them."""
        return {part.name: part.server for part in self.parts if part.server is not None}

    @property
    def homepage_url(self) -> str:
        """The homepage when a page may link to it: only an ``http`` or ``https`` URL."""
        return self.homepage if urlsplit(self.homepage).scheme in ("http", "https") else ""

    @property
    def lists_parts(self) -> bool:
        return any(not part.hidden_from_model for part in self.prompts)

    @property
    def tokens(self) -> int:
        """About how many tokens the listed parts' names and descriptions add to a request, to the nearest 100; 0 when
        they add fewer than 100."""
        characters = sum(len(part.name) + len(part.description) for part in self.prompts if not part.hidden_from_model)
        tokens = characters / CHARACTERS_PER_TOKEN
        return 0 if tokens < 100 else int((tokens + 50) // 100) * 100


class SafeText:
    """Makes a plugin's own strings safe to store and show: a stored manifest can hold no NUL or lone surrogate."""

    _UNSAFE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f\ud800-\udfff]")
    _BIDI = frozenset("\u061c\u200e\u200f\u202a\u202b\u202c\u202d\u202e\u2066\u2067\u2068\u2069")

    @classmethod
    def clean(cls, value: str, limit: int | None = DESCRIPTION_MAX_LENGTH) -> str:
        return cls.safe(value).strip()[:limit]

    @classmethod
    def safe(cls, value: str) -> str:
        """``value`` whole, without the characters that can't be stored."""
        return cls._UNSAFE.sub("", value)

    @classmethod
    def is_name(cls, name: str) -> bool:
        """Whether Claude Code can load ``name``: not empty nor a relative directory, without spaces, ``@``, ``:``,
        separators, control or bidirectional-formatting characters."""
        return name not in ("", ".", "..") and not any(
            char in "@:/\\" or char.isspace() or char in cls._BIDI or unicodedata.category(char) in ("Cc", "Cs")
            for char in name
        )


class JsonObject:
    """The JSON object a file holds, as Claude Code parses it."""

    @classmethod
    def parse(cls, content: bytes) -> dict[str, Any]:
        """Raises :class:`PartSkippedError` when ``content`` holds anything else."""
        try:
            data = json.loads(cls.decode(content), parse_constant=cls._refuse_constant)
        except ValueError, RecursionError:
            raise PartSkippedError(Code.NOT_JSON) from None
        if not isinstance(data, dict):
            raise PartSkippedError(Code.NOT_OBJECT)
        return data

    @staticmethod
    def decode(content: bytes) -> str:
        try:
            return content.decode("utf-8-sig")
        except UnicodeDecodeError:
            raise PartSkippedError(Code.NOT_UTF8) from None

    @staticmethod
    def _refuse_constant(name: str) -> None:
        raise ValueError(f"{name} is not JSON")


class _Files:
    """The plugin's files, asked for by the paths a manifest declares."""

    def __init__(self, files: Mapping[str, PluginFile]) -> None:
        self._files = files
        self._directories = {""}
        for path in files:
            while path := posixpath.dirname(path):
                if path in self._directories:
                    break
                self._directories.add(path)

    def __contains__(self, path: str) -> bool:
        return path in self._files

    def is_directory(self, path: str) -> bool:
        return path in self._directories

    def under(self, directory: str, suffix: str) -> list[str]:
        prefix = f"{directory}/" if directory else ""
        return sorted(path for path in self._files if path.startswith(prefix) and path.endswith(suffix))

    def text(self, path: str) -> str:
        return JsonObject.decode(self._files[path].content)

    def json_object(self, path: str) -> dict[str, Any]:
        return JsonObject.parse(self._files[path].content)


class ManifestFields:
    """Checks the values of ``plugin.json``, or of a marketplace entry, which shares its fields; the first that breaks
    Claude Code's format refuses it."""

    STRINGS = ("version", "description", "displayName", "homepage", "license")
    LSP_FIELDS = frozenset({
        "command",
        "extensionToLanguage",
        "args",
        "transport",
        "env",
        "initializationOptions",
        "settings",
        "workspaceFolder",
        "startupTimeout",
        "shutdownTimeout",
        "requestTimeout",
        "restartOnCrash",
        "maxRestarts",
        "diagnostics",
    })
    MONITOR_FIELDS = frozenset({"name", "command", "description", "when"})
    CHANNEL_FIELDS = frozenset({"server", "displayName", "userConfig"})
    OPTION_KEY = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
    OPTION_TYPES = ("string", "number", "boolean", "directory", "file")
    OPTION_FIELDS = frozenset({
        "type",
        "title",
        "description",
        "required",
        "default",
        "options",
        "multiple",
        "sensitive",
        "min",
        "max",
    })
    MAX_CHOICE_LENGTH = 64
    MAX_DEFAULT_LENGTH = 16 * 1024
    MAX_HOMEPAGE_LENGTH = 2048

    @classmethod
    def check(cls, data: Mapping[str, Any]) -> None:
        """Checks the fields that name no part; the reader checks the others as it reads them."""
        for name in cls.STRINGS:
            cls.string(data, name)
        if (author := data.get("author")) is not None:
            cls.is_object(author, "author")
            cls.string(author, "name", label="author.name", required=True)
        cls.strings(data, "keywords")
        cls.boolean(data, "defaultEnabled")
        for name in ("metadata", "engines", "experimental"):
            if data.get(name) is not None:
                cls.is_object(data[name], name)
        for entry in cls.entries(data, "dependencies"):
            if not isinstance(entry, str):
                cls.is_object(entry, "dependencies")
                cls.string(entry, "name", label="dependencies.name", required=True)
        for entry in cls.entries(data, "channels"):
            cls.strict(entry, "channels", cls.CHANNEL_FIELDS, required=("server",))
            cls.options(entry.get("userConfig"), "channels.userConfig")
        cls.options(data.get("userConfig"), "userConfig")

    @classmethod
    def check_parts(cls, data: Mapping[str, Any]) -> None:
        """Checks how the fields that name parts are written, without the files they name."""
        commands = data.get("commands")
        if isinstance(commands, dict):
            for key, command in commands.items():
                cls.command(command, SafeText.clean(f"commands.{key}", 200))
        else:
            cls._check_paths(commands, "commands")
        for name in ("skills", "agents", "outputStyles", "workflows"):
            cls._check_paths(data.get(name), name)
        for name in ("hooks", "mcpServers", "lspServers"):
            cls._check_mixed(data.get(name), name)
        for group in (data, data.get("experimental") or {}):
            cls._check_paths(group.get("themes"), "experimental.themes")
            monitors = group.get("monitors")
            if isinstance(monitors, list):
                cls.monitors(monitors, "experimental.monitors")
            else:
                cls._check_paths(monitors, "experimental.monitors")

    @classmethod
    def _check_mixed(cls, value: Any, name: str) -> None:
        """Checks a field that holds paths, objects, or a list of both."""
        items = value if isinstance(value, list) else [] if value is None else [value]
        for item in items:
            if not isinstance(item, dict):
                cls._check_paths([item], name)
            elif name == "lspServers":
                cls.lsp_servers(item)

    @classmethod
    def _check_paths(cls, value: Any, name: str) -> None:
        for path in cls.paths(value, name) or []:
            if name == "mcpServers" and path.startswith("https://"):
                continue
            if f"{posixpath.normpath(path)}/".startswith("../"):
                raise PluginRefusedError.invalid_manifest(Code.FIELD_VALUE, field=name)
            if not cls.is_relative(path, name):
                raise PluginRefusedError.invalid_manifest(Code.PATH_PREFIX, field=name, path=SafeText.clean(path, 200))

    @staticmethod
    def is_relative(path: str, name: str) -> bool:
        return path.startswith("./") or (name == "skills" and path == ".")

    @classmethod
    def monitors(cls, monitors: Iterable[Any], label: str) -> None:
        for monitor in monitors:
            cls.strict(monitor, label, cls.MONITOR_FIELDS, required=("name", "command", "description"))

    @staticmethod
    def paths(value: Any, label: str) -> list[str] | None:
        """The paths of a field that holds one or a list of them; ``None`` when it holds none."""
        if value is None:
            return None
        paths = [value] if isinstance(value, str) else value
        if not isinstance(paths, list) or not all(isinstance(path, str) for path in paths):
            raise PluginRefusedError.invalid_manifest(Code.FIELD_PATH, field=label)
        return paths

    @classmethod
    def command(cls, command: Any, label: str) -> tuple[str, str, str]:
        """The source, the content and the description of a command ``plugin.json`` maps to its name."""
        cls.is_object(command, label)
        source, content, description = (
            cls.string(command, name, label=f"{label}.{name}") for name in ("source", "content", "description")
        )
        if bool(source) == bool(content):
            raise PluginRefusedError.invalid_manifest(Code.COMMAND_SOURCE, field=label)
        return source, content, description

    @classmethod
    def homepage(cls, data: Mapping[str, Any]) -> str:
        """The homepage as it is stored: a URL, or empty for one that is too long, since a cut one leads elsewhere."""
        homepage = cls.string(data, "homepage")
        homepage = SafeText.safe(homepage).strip()
        if not homepage:
            return ""
        try:
            valid = bool(urlsplit(homepage).scheme)
        except ValueError:
            valid = False
        if not valid:
            raise PluginRefusedError.invalid_manifest(Code.FIELD_URL, field="homepage")
        return homepage if len(homepage) <= cls.MAX_HOMEPAGE_LENGTH else ""

    @staticmethod
    def string(data: Mapping[str, Any], name: str, *, label: str = "", required: bool = False) -> str:
        value = data.get(name)
        if value is None and not required:
            return ""
        if value is None or (required and value == ""):
            raise PluginRefusedError.invalid_manifest(Code.FIELD_MISSING, field=label or name)
        if not isinstance(value, str):
            raise PluginRefusedError.invalid_manifest(Code.FIELD_STRING, field=label or name)
        return value

    @staticmethod
    def strings(data: Mapping[str, Any], name: str, *, label: str = "") -> list[str]:
        value = data.get(name)
        if value is None:
            return []
        if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
            raise PluginRefusedError.invalid_manifest(Code.FIELD_STRINGS, field=label or name)
        return value

    @staticmethod
    def boolean(data: Mapping[str, Any], name: str, *, label: str = "") -> bool:
        value = data.get(name)
        if value is not None and not isinstance(value, bool):
            raise PluginRefusedError.invalid_manifest(Code.FIELD_BOOLEAN, field=label or name)
        return bool(value)

    @staticmethod
    def is_object(value: Any, label: str) -> None:
        if not isinstance(value, dict):
            raise PluginRefusedError.invalid_manifest(Code.FIELD_OBJECT, field=label)

    @staticmethod
    def entries(data: Mapping[str, Any], name: str) -> list[Any]:
        value = data.get(name)
        if value is None:
            return []
        if not isinstance(value, list):
            raise PluginRefusedError.invalid_manifest(Code.FIELD_LIST, field=name)
        return value

    @classmethod
    def strict(cls, value: Any, label: str, known: frozenset[str], *, required: Iterable[str] = ()) -> None:
        """An object that may hold only ``known`` fields, among them a string for each of ``required``."""
        cls.is_object(value, label)
        for name in value:
            if name not in known:
                raise PluginRefusedError.invalid_manifest(
                    Code.FIELD_UNKNOWN, field=SafeText.clean(f"{label}.{name}", 200)
                )
        for name in required:
            cls.string(value, name, label=f"{label}.{name}", required=True)

    @classmethod
    def lsp_servers(cls, servers: Mapping[str, Any]) -> None:
        for name, server in servers.items():
            label = SafeText.clean(f"lspServers.{name}", 200)
            cls.strict(server, label, cls.LSP_FIELDS, required=("command",))
            if not server.get("extensionToLanguage"):
                raise PluginRefusedError.invalid_manifest(Code.FIELD_MISSING, field=f"{label}.extensionToLanguage")
            cls.is_object(server["extensionToLanguage"], f"{label}.extensionToLanguage")

    @classmethod
    def options(cls, value: Any, label: str) -> None:
        if value is None:
            return
        cls.is_object(value, label)
        for key, option in value.items():
            if not cls.OPTION_KEY.fullmatch(key):
                raise PluginRefusedError.invalid_manifest(Code.OPTION_KEY, key=SafeText.clean(key, 200))
            cls._option(option, SafeText.clean(f"{label}.{key}", 200))

    @classmethod
    def _option(cls, option: Any, label: str) -> None:
        cls.strict(option, label, cls.OPTION_FIELDS, required=("type", "title", "description"))
        if option["type"] not in cls.OPTION_TYPES:
            raise PluginRefusedError.invalid_manifest(Code.FIELD_VALUE, field=f"{label}.type")
        flags = {name: cls.boolean(option, name, label=f"{label}.{name}") for name in ("multiple", "sensitive")}
        cls.boolean(option, "required", label=f"{label}.required")
        for name in ("min", "max"):
            if option.get(name) is not None and not cls._is_number(option[name]):
                raise PluginRefusedError.invalid_manifest(Code.FIELD_NUMBER, field=f"{label}.{name}")
        default = option.get("default")
        if not (
            default is None
            or isinstance(default, str | bool)
            or cls._is_number(default)
            or (isinstance(default, list) and all(isinstance(item, str) for item in default))
        ):
            raise PluginRefusedError.invalid_manifest(Code.FIELD_VALUE, field=f"{label}.default")
        if isinstance(default, str | list) and sum(map(len, default)) > cls.MAX_DEFAULT_LENGTH:
            raise PluginRefusedError.invalid_manifest(
                Code.FIELD_LENGTH, field=f"{label}.default", max=cls.MAX_DEFAULT_LENGTH
            )
        if option.get("options") is None:
            return
        choices = cls.strings(option, "options", label=f"{label}.options")
        if (
            option["type"] != "string"
            or any(flags.values())
            or not choices
            or any(not 0 < len(choice) <= cls.MAX_CHOICE_LENGTH for choice in choices)
        ):
            raise PluginRefusedError.invalid_manifest(Code.FIELD_VALUE, field=f"{label}.options")
        if (default is None and not option.get("required")) or (default is not None and default not in choices):
            raise PluginRefusedError.invalid_manifest(Code.FIELD_VALUE, field=f"{label}.default")

    @staticmethod
    def _is_number(value: Any) -> bool:
        try:
            return isinstance(value, int | float) and not isinstance(value, bool) and math.isfinite(value)
        except OverflowError:
            return False


class _Found(NamedTuple):
    """A skill, command or agent file, before its frontmatter is read."""

    kind: PartKind
    path: str
    namespace: tuple[str, ...]
    """The subfolders that come before the name."""
    default_name: str
    text: str | None = None
    """The command's text when ``plugin.json`` holds it."""
    description: str = ""
    """The description ``plugin.json`` gives, over the file's."""


class ManifestReader:
    """Builds the effective manifest of one plugin's files.

    Args:
        files: The plugin's files, by path under its root.
        folder_name: The plugin's name when it has no ``plugin.json``.
        subdirectory: Where the plugin's root is in its repository, for the refusal when no plugin is there.
        check: Called for each declared path and each part; what it raises ends the read.
    """

    DIRECTORY_PARTS = (
        ("outputStyles", "output-styles", PartKind.OUTPUT_STYLES, Code.OUTPUT_STYLES),
        ("workflows", "workflows", PartKind.WORKFLOWS, Code.WORKFLOWS),
        ("experimental.themes", "themes", PartKind.THEMES, Code.THEMES),
    )
    KIND_ORDER = list(PartKind)
    # Claude Code names a part after its file when its ``name`` is longer.
    MAX_PART_NAME_LENGTH = 256
    FRONTMATTER = re.compile(r"---[^\S\n]*\n(.*?)^---[^\S\n]*$\n?", re.DOTALL | re.MULTILINE)
    MAX_FRONTMATTER_BYTES = 64 * 1024
    # PyYAML lets the built-in ones out when a value doesn't fit its tag, such as ``!!bool maybe``.
    YAML_ERRORS = (yaml.YAMLError, ArithmeticError, AttributeError, LookupError, RecursionError, TypeError, ValueError)

    def __init__(
        self,
        files: Mapping[str, PluginFile],
        *,
        folder_name: str,
        subdirectory: str = "",
        check: Callable[[], None] = lambda: None,
    ) -> None:
        self._files = _Files(files)
        self._folder_name = folder_name
        self._subdirectory = subdirectory
        self._check = check
        self._data: dict[str, Any] = {}
        self._skipped: list[SkippedPart] = []

    def read(self) -> Manifest:
        """The plugin's manifest.

        Raises :class:`PluginRefusedError` when the plugin breaks Claude Code's format.
        """
        self._data = self._plugin_json()
        name = self._plugin_name()
        ManifestFields.check(self._data)
        homepage = ManifestFields.homepage(self._data)
        parts = [*self._named_parts(name), *self._mcp_servers()]
        self._skip_hooks()
        self._skip_lsp_servers()
        self._skip_unsupported()
        if MANIFEST_PATH not in self._files and not parts and not self._skipped:
            raise self._no_plugin()
        author = self._data.get("author") or {}
        return Manifest(
            name=name,
            version=SafeText.clean(self._data.get("version") or "", 100),
            description=SafeText.clean(self._data.get("description") or ""),
            author=SafeText.clean(author.get("name") or "", 200),
            homepage=homepage,
            parts=tuple(sorted(parts, key=lambda part: (self.KIND_ORDER.index(part.kind), part.name))),
            skipped=tuple(
                sorted(self._skipped, key=lambda part: (self.KIND_ORDER.index(part.kind), part.path, part.name))
            ),
            options=self._clean_options(),
        )

    def _no_plugin(self) -> PluginRefusedError:
        if self._subdirectory:
            return PluginRefusedError.invalid_manifest(Code.NO_PLUGIN_AT, path=self._subdirectory)
        return PluginRefusedError.invalid_manifest(Code.NO_PLUGIN)

    def _plugin_json(self) -> dict[str, Any]:
        if MANIFEST_PATH not in self._files:
            return {}
        try:
            return self._files.json_object(MANIFEST_PATH)
        except PartSkippedError as problem:
            raise PluginRefusedError.invalid_manifest(problem.reason.code) from None

    def _plugin_name(self) -> str:
        name = self._folder_name
        if MANIFEST_PATH in self._files:
            name = ManifestFields.string(self._data, "name", required=True)
        if not SafeText.is_name(name):
            raise PluginRefusedError.invalid_manifest(Code.BAD_NAME, name=SafeText.clean(name, 200))
        if len(name) > PLUGIN_NAME_MAX_LENGTH:
            raise PluginRefusedError.invalid_manifest(Code.NAME_LENGTH, max=PLUGIN_NAME_MAX_LENGTH)
        return name

    def _clean_options(self) -> dict[str, dict[str, Any]]:
        def safe(value: Any) -> Any:
            if isinstance(value, str):
                return SafeText.safe(value)
            return [safe(item) for item in value] if isinstance(value, list) else value

        return {
            key: {name: safe(value) for name, value in option.items()}
            | {name: SafeText.clean(option[name]) for name in ("title", "description")}
            for key, option in (self._data.get("userConfig") or {}).items()
        }

    def _value(self, name: str) -> Any:
        """The value of a field, or of a field of ``experimental``, which Claude Code also reads at the top level."""
        inner = name.removeprefix("experimental.")
        if inner == name:
            return self._data.get(name)
        value = (self._data.get("experimental") or {}).get(inner)
        return self._data.get(inner) if value is None else value

    def _paths(self, name: str) -> list[str] | None:
        """The paths a field declares, checked, each once; ``None`` when it declares none."""
        paths = ManifestFields.paths(self._value(name), name)
        return None if paths is None else list(dict.fromkeys(self._path(path, name) for path in paths))

    def _path(self, declared: str, name: str) -> str:
        """``declared`` as a path under the plugin root; empty for the root itself."""
        self._check()
        normal = posixpath.normpath(declared)
        if declared.startswith("/") or normal == ".." or normal.startswith("../"):
            raise PluginRefusedError(Code.UNSAFE_FILES)
        shown = {"field": name, "path": SafeText.clean(declared, 200)}
        if not ManifestFields.is_relative(declared, name):
            raise PluginRefusedError.invalid_manifest(Code.PATH_PREFIX, **shown)
        path = "" if normal == "." else normal
        if path not in self._files and not self._files.is_directory(path):
            raise PluginRefusedError.invalid_manifest(Code.PATH_MISSING, **shown)
        return path

    def _named_parts(self, plugin: str) -> list[Part]:
        parts: dict[tuple[bool, str], Part] = {}
        found = [*self._skill_files(plugin), *self._command_files(), *self._agent_files()]
        if len(found) > settings.MAX_FILES:
            raise PluginRefusedError.too_large()
        # The first to claim a name keeps it, and Claude Code gives a skill's name priority over a command's.
        for item in sorted(
            dict.fromkeys(found), key=lambda item: (self.KIND_ORDER.index(item.kind), item.path, item.default_name)
        ):
            self._check()
            name = item.default_name
            try:
                part = self._part(plugin, item)
                name = part.name.removeprefix(f"{plugin}:")
                key = (item.kind == PartKind.AGENT, part.name)
                if key in parts:
                    raise PartSkippedError(Code.NAME_CLASH, name=part.name)
                parts[key] = part
            except PartSkippedError as problem:
                self._skip(item.kind, item.path or MANIFEST_PATH, problem.reason, name)
        return list(parts.values())

    def _skill_files(self, plugin: str) -> Iterator[_Found]:
        declared = self._paths("skills")
        directories = ["skills"] if self._files.is_directory("skills") else []
        if declared is None and not directories:
            # A plugin that is one skill keeps it at its root.
            directories = [""] if "SKILL.md" in self._files else []
        for directory in dict.fromkeys([*directories, *(declared or [])]):
            self._check()
            if directory in self._files:
                raise PluginRefusedError.invalid_manifest(
                    Code.PATH_NOT_DIRECTORY, field="skills", path=SafeText.clean(directory, 200)
                )
            own = posixpath.join(directory, "SKILL.md")
            if own in self._files:
                yield _Found(PartKind.SKILL, own, (), posixpath.basename(directory) or plugin)
                continue
            for path in self._files.under(directory, "/SKILL.md"):
                folder = posixpath.dirname(path)
                if posixpath.dirname(folder) == directory:
                    yield _Found(PartKind.SKILL, path, (), posixpath.basename(folder))

    def _command_files(self) -> Iterator[_Found]:
        declared = self._data.get("commands")
        if isinstance(declared, dict):
            yield from self._mapped_commands(declared)
            return
        paths = self._paths("commands")
        for path in ["commands"] if paths is None else paths:
            self._check()
            if path in self._files:
                yield self._single_file(PartKind.COMMAND, path, "commands")
            else:
                yield from self._directory_files(PartKind.COMMAND, path)

    def _mapped_commands(self, commands: Mapping[str, Any]) -> Iterator[_Found]:
        for key, command in commands.items():
            label = SafeText.clean(f"commands.{key}", 200)
            source, content, description = ManifestFields.command(command, label)
            path = self._single_file(PartKind.COMMAND, self._path(source, label), label).path if source else ""
            *namespace, name = key.split(":")
            yield _Found(PartKind.COMMAND, path, tuple(namespace), name, content or None, description)

    def _agent_files(self) -> Iterator[_Found]:
        paths = self._paths("agents")
        if paths is None:
            yield from self._directory_files(PartKind.AGENT, "agents")
            return
        for path in paths:
            yield self._single_file(PartKind.AGENT, path, "agents")

    def _single_file(self, kind: PartKind, path: str, label: str) -> _Found:
        if path not in self._files or not path.endswith(".md"):
            raise PluginRefusedError.invalid_manifest(
                Code.PATH_NOT_MARKDOWN, field=label, path=SafeText.clean(path, 200)
            )
        return _Found(kind, path, (), posixpath.basename(path).removesuffix(".md"))

    def _directory_files(self, kind: PartKind, directory: str) -> Iterator[_Found]:
        for path in self._files.under(directory, ".md"):
            *namespace, name = posixpath.relpath(path, directory or ".").removesuffix(".md").split("/")
            yield _Found(kind, path, tuple(namespace), name)

    def _part(self, plugin: str, item: _Found) -> Part:
        text = self._files.text(item.path) if item.text is None else item.text
        frontmatter = self._frontmatter(text)
        name = self._scalar(frontmatter.get("name")).removeprefix(f"{plugin}:")
        if not name or len(name) > self.MAX_PART_NAME_LENGTH:
            name = item.default_name
        # A command never takes its frontmatter name, but one Claude Code refuses still skips it.
        segments = [*item.namespace, item.default_name if item.kind == PartKind.COMMAND else name]
        for segment in [*segments, name]:
            if not SafeText.is_name(segment):
                raise PartSkippedError(Code.BAD_NAME, name=SafeText.clean(segment, 200))
        full_name = ":".join([plugin, *segments])
        if item.kind == PartKind.AGENT:
            return self._agent(full_name, item.path, frontmatter)
        return Part(
            kind=item.kind,
            name=full_name,
            path=item.path,
            description=self._description(item.description, frontmatter, self.body(text)),
            content=SafeText.safe(item.text).strip() if item.text is not None else "",
            hidden_from_model=self._flag(frontmatter.get("disable-model-invocation"), default=False),
            hidden_from_people=not self._flag(frontmatter.get("user-invocable"), default=True),
        )

    @classmethod
    def _agent(cls, name: str, path: str, frontmatter: Mapping[str, Any]) -> Part:
        description = SafeText.clean(cls._scalar(frontmatter.get("description")))
        if not description:
            raise PartSkippedError(Code.FIELD_MISSING, field="description")
        return Part(PartKind.AGENT, name, path, description, agent=PluginAgent.read(frontmatter))

    @classmethod
    def body(cls, text: str) -> str:
        """What follows the frontmatter of a part's file; all of ``text`` when it has none."""
        match = cls.FRONTMATTER.match(text)
        return text[match.end() :] if match else text

    @classmethod
    def _frontmatter(cls, text: str) -> dict[str, Any]:
        if text.partition("\n")[0].rstrip() != "---":
            return {}
        match = cls.FRONTMATTER.match(text)
        if match is None:
            raise PartSkippedError(Code.FRONTMATTER_YAML)
        if len(match[1].encode(errors="surrogatepass")) > cls.MAX_FRONTMATTER_BYTES:
            raise PartSkippedError(Code.FRONTMATTER_SIZE, size=cls.MAX_FRONTMATTER_BYTES)
        try:
            data = yaml.safe_load(match[1])
        except cls.YAML_ERRORS:
            raise PartSkippedError(Code.FRONTMATTER_YAML) from None
        if data is None:
            data = {}
        if not isinstance(data, dict):
            raise PartSkippedError(Code.FRONTMATTER_TYPE)
        return data

    @staticmethod
    def _scalar(value: Any) -> str:
        """``value`` as text when it is a single value; a list or a mapping counts as none, since one that repeats
        itself through YAML aliases could print as gigabytes."""
        try:
            return str(value).strip() if isinstance(value, str | int | float) else ""
        except ValueError:
            # Python refuses to print an integer of thousands of digits.
            raise PartSkippedError(Code.FRONTMATTER_YAML) from None

    @classmethod
    def _description(cls, declared: str, frontmatter: Mapping[str, Any], body: str) -> str:
        description = declared or cls._scalar(frontmatter.get("description"))
        if not description:
            lines = (line.strip().lstrip("#").strip() for line in body.splitlines())
            description = next((line for line in lines if line.strip("-")), "")
        if when := cls._scalar(frontmatter.get("when_to_use")):
            description = f"{description} - {when}" if description else when
        return SafeText.clean(description)

    @classmethod
    def _flag(cls, value: Any, *, default: bool) -> bool:
        match cls._scalar(value).lower():
            case "true" | "yes" | "on" | "1":
                return True
            case "false" | "no" | "off" | "0":
                return False
        return default

    def _skip(self, kind: PartKind, path: str, reason: Reason, name: str = "") -> None:
        if len(self._skipped) >= settings.MAX_FILES:
            raise PluginRefusedError.too_large()
        self._skipped.append(SkippedPart(kind, SafeText.clean(path), reason, SafeText.clean(name, 200)))

    def _merged(self, name: str, default: str) -> Iterator[tuple[str, dict[str, Any] | None]]:
        """What a field that merges with a default file holds: each file's path with ``None``, and each inline object
        with ``plugin.json``'s path."""
        if default in self._files:
            yield default, None
        value = self._data.get(name)
        if value is None:
            return
        seen = {default}
        for item in value if isinstance(value, list) else [value]:
            self._check()
            if isinstance(item, dict):
                yield MANIFEST_PATH, item
            elif not isinstance(item, str):
                raise PluginRefusedError.invalid_manifest(Code.FIELD_PATH, field=name)
            else:
                bundle = name == "mcpServers" and self._is_bundle(item)
                path = item if bundle and item.startswith("https://") else self._path(item, name)
                if not bundle and (path not in self._files or not path.endswith(".json")):
                    raise PluginRefusedError.invalid_manifest(
                        Code.PATH_NOT_JSON, field=name, path=SafeText.clean(item, 200)
                    )
                if path not in seen:
                    seen.add(path)
                    yield path, None

    @staticmethod
    def _is_bundle(path: str) -> bool:
        return path.endswith((".mcpb", ".dxt"))

    def _skip_hooks(self) -> None:
        for path, _inline in self._merged("hooks", "hooks/hooks.json"):
            self._skip(PartKind.HOOKS, path, Reason.of(Code.HOOKS))

    def _mcp_servers(self) -> Iterator[Part]:
        servers: dict[str, tuple[str, Any]] = {}
        for path, inline in self._merged("mcpServers", ".mcp.json"):
            if self._is_bundle(path):
                self._skip(PartKind.MCP_SERVER, path, Reason.of(Code.MCP_TRANSPORT))
                continue
            try:
                entries = self._servers(self._files.json_object(path) if inline is None else inline)
            except PartSkippedError as problem:
                self._skip(PartKind.MCP_SERVER, path, problem.reason)
                continue
            servers |= {name: (path, server) for name, server in entries.items()}
        options = self._data.get("userConfig") or {}
        if len(servers) > settings.MAX_FILES:
            raise PluginRefusedError.too_large()
        tool_names: set[str] = set()
        for name, (path, data) in sorted(servers.items()):
            self._check()
            try:
                self._check_server_name(name)
                server = PluginMcpServer.read(data, options)
                if (tool_name := PluginMcpServer.tool_name_part(name)) in tool_names:
                    raise PartSkippedError(Code.NAME_CLASH, name=name)
            except PartSkippedError as problem:
                self._skip(PartKind.MCP_SERVER, path, problem.reason, name)
                continue
            tool_names.add(tool_name)
            yield Part(PartKind.MCP_SERVER, name, path, server=server)

    @classmethod
    def _check_server_name(cls, name: str) -> None:
        if not name.strip() or name != SafeText.clean(name, len(name)) or not name.isprintable():
            raise PartSkippedError(Code.BAD_NAME, name=SafeText.clean(name, 200))
        if len(name) > PluginMcpServer.MAX_NAME_LENGTH:
            raise PartSkippedError(Code.NAME_LENGTH, max=PluginMcpServer.MAX_NAME_LENGTH)

    @staticmethod
    def _servers(data: dict[str, Any]) -> dict[str, Any]:
        wrapped = data.get("mcpServers", data)
        if not isinstance(wrapped, dict):
            raise PartSkippedError(Code.FIELD_OBJECT, field="mcpServers")
        return wrapped

    def _skip_lsp_servers(self) -> None:
        servers: dict[str, str] = {}
        for path, inline in self._merged("lspServers", ".lsp.json"):
            if inline is not None:
                ManifestFields.lsp_servers(inline)
                servers |= dict.fromkeys(inline, path)
                continue
            try:
                servers |= dict.fromkeys(self._files.json_object(path), path)
            except PartSkippedError:
                self._skip(PartKind.LSP_SERVER, path, Reason.of(Code.LSP_SERVERS))
        for name, path in servers.items():
            self._skip(PartKind.LSP_SERVER, path, Reason.of(Code.LSP_SERVERS), name)

    def _skip_unsupported(self) -> None:
        for name, default, kind, code in self.DIRECTORY_PARTS:
            paths = self._paths(name)
            if paths is None:
                paths = [default] if self._files.is_directory(default) else []
            for path in paths:
                shown = path if path in self._files else f"{path or '.'}/"
                self._skip(kind, shown, Reason.of(code))
        self._skip_monitors()
        for channel in self._data.get("channels") or []:
            self._skip(PartKind.CHANNEL, MANIFEST_PATH, Reason.of(Code.CHANNELS), channel["server"])
        if self._files.is_directory("bin"):
            self._skip(PartKind.BIN, "bin/", Reason.of(Code.BIN))

    def _skip_monitors(self) -> None:
        name = "experimental.monitors"
        value = self._value(name)
        if value is None:
            paths = ["monitors/"] if self._files.is_directory("monitors") else []
        elif isinstance(value, list):
            ManifestFields.monitors(value, name)
            paths = [MANIFEST_PATH] if value else []
        else:
            paths = self._paths(name) or []
        for path in paths:
            self._skip(PartKind.MONITORS, path, Reason.of(Code.MONITORS))
