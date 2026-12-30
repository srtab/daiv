"""Reads what a plugin adds, from its ``plugin.json``, the marketplace entry it is installed from, and Claude Code's
default directories.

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
from plugins.hooks import HooksFile, PluginHook
from plugins.mcp_servers import PluginMcpServer
from plugins.reasons import Code, PartSkippedError, PluginRefusedError, Reason

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Iterator

    from django.utils.functional import _StrPromise

    from plugins.hooks import DeclaredHook
    from plugins.sources import PluginFile

MANIFEST_PATH = ".claude-plugin/plugin.json"
MARKETPLACE_PATH = ".claude-plugin/marketplace.json"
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
    """A skill, a command, an agent, a hook or an MCP server the plugin adds.

    Args:
        name: Its full name, ``<plugin>:<name>``; an MCP server's is the name the plugin gives it, and a hook's its
            event.
        path: Its file in the plugin; empty for a command whose text is in ``plugin.json``, and
            :data:`MARKETPLACE_PATH` for one whose text is in the marketplace's entry.
        content: That text.
        hidden_from_model: Its frontmatter sets ``disable-model-invocation: true``.
        hidden_from_people: Its frontmatter sets ``user-invocable: false``.
        server: How to reach it, for an MCP server.
        agent: The model and the tools it asks for, for an agent.
        hook: What it runs and when, for a hook.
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
    hook: PluginHook | None = None

    @property
    def file(self) -> str:
        """Its file in the plugin's archive; empty for text that isn't in a file of its own."""
        return "" if self.path == MARKETPLACE_PATH else self.path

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
        if "hook" in data:
            fields["hook"] = PluginHook.from_dict(data["hook"])
        return cls(**fields)

    def as_dict(self) -> dict[str, Any]:
        data = {**asdict(self), "kind": self.kind.value}
        # A part without one leaves the key out: with it, every manifest stored before would change its digest.
        for name in ("server", "agent", "hook"):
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
    def hooks(self) -> list[PluginHook]:
        """The hooks, in the order the plugin declares them."""
        return [part.hook for part in self.parts if part.hook is not None]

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
    """The description a manifest gives, over the file's."""

    @property
    def place(self) -> tuple[str, tuple[str, ...], str]:
        """The file and the name it gets: the same command, whoever names it."""
        return self.path, self.namespace, self.default_name


@dataclass(frozen=True)
class ListedManifest:
    """What a marketplace's entry says of its plugin, in ``plugin.json``'s own fields. The listing checked them.

    Args:
        data: The entry.
        is_repository_root: Whether the plugin is the root of the marketplace's repository.
    """

    data: Mapping[str, Any]
    is_repository_root: bool = False

    COMPONENTS = ("commands", "agents", "skills", "hooks", "outputStyles", "themes")
    # The other fields that name parts count only in a plugin without a ``plugin.json``.
    ALWAYS_READ = (*COMPONENTS, "workflows", "monitors", "experimental")

    @property
    def is_strict(self) -> bool:
        return self.data.get("strict") is not False

    @property
    def declares_parts(self) -> bool:
        """Whether it names parts in a field Claude Code refuses beside a ``plugin.json`` when it isn't strict."""
        experimental = self.data.get("experimental") or {}
        return any(self.data.get(name) is not None for name in self.COMPONENTS) or (
            experimental.get("themes") is not None
        )

    def beside_plugin_json(self) -> dict[str, Any]:
        """The fields that still name parts when the plugin has a ``plugin.json``.

        Raises :class:`PluginRefusedError` when the two conflict.
        """
        if not self.is_strict and self.declares_parts:
            raise PluginRefusedError(Code.CONFLICTING_MANIFESTS)
        return {name: value for name, value in self.data.items() if name in self.ALWAYS_READ}


class ManifestReader:
    """Builds the effective manifest of one plugin's files.

    Args:
        files: The plugin's files, by path under its root.
        folder_name: The plugin's name when it has no ``plugin.json``.
        subdirectory: Where the plugin's root is in its repository, for the refusal when no plugin is there.
        check: Called for each declared path and each part; what it raises ends the read.
        listed: The marketplace's entry, for a plugin installed from one.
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
        listed: ListedManifest | None = None,
    ) -> None:
        self._files = _Files(files)
        self._folder_name = folder_name
        self._subdirectory = subdirectory
        self._check = check
        self._listed = listed
        self._has_plugin_json = MANIFEST_PATH in files
        self._data: dict[str, Any] = {}
        self._entry: Mapping[str, Any] = {}
        self._skipped: list[SkippedPart] = []

    def read(self) -> Manifest:
        """The plugin's manifest.

        Raises :class:`PluginRefusedError` when the plugin breaks Claude Code's format.
        """
        self._data = self._plugin_json()
        listed: Mapping[str, Any] = {}
        if self._listed is not None:
            listed = self._listed.data
            self._entry = self._listed.beside_plugin_json() if self._has_plugin_json else listed
        name = self._plugin_name()
        ManifestFields.check(self._data)
        homepage = ManifestFields.homepage(listed) or ManifestFields.homepage(self._data)
        parts = [*self._named_parts(name), *self._mcp_servers(), *self._hooks()]
        self._skip_lsp_servers()
        self._skip_unsupported()
        if not self._has_plugin_json and self._listed is None and not parts and not self._skipped:
            raise self._no_plugin()
        return Manifest(
            name=name,
            version=self._shown(self._data, "version", 100) or self._shown(listed, "version", 100),
            description=self._shown(listed, "description") or self._shown(self._data, "description"),
            author=self._author(listed) or self._author(self._data),
            homepage=homepage,
            parts=self.in_order(parts),
            skipped=self.skipped_in_order(self._skipped),
            options=self._clean_options(),
        )

    @classmethod
    def in_order(cls, parts: Iterable[Part]) -> tuple[Part, ...]:
        """``parts`` as a manifest keeps them: hooks stay in the order they were read, which gives their position."""

        def key(part: Part) -> tuple[int, str]:
            return cls.KIND_ORDER.index(part.kind), "" if part.kind == PartKind.HOOKS else part.name

        return tuple(sorted(parts, key=key))

    @classmethod
    def skipped_in_order(cls, skipped: Iterable[SkippedPart]) -> tuple[SkippedPart, ...]:
        return tuple(sorted(skipped, key=lambda part: (cls.KIND_ORDER.index(part.kind), part.path, part.name)))

    @staticmethod
    def _shown(data: Mapping[str, Any], name: str, limit: int = DESCRIPTION_MAX_LENGTH) -> str:
        return SafeText.clean(data.get(name) or "", limit)

    @classmethod
    def _author(cls, data: Mapping[str, Any]) -> str:
        return cls._shown(data.get("author") or {}, "name", 200)

    @property
    def _base(self) -> Mapping[str, Any]:
        """Whose fields that name no part of their own count: ``plugin.json``'s, or without one the entry's."""
        return self._data if self._has_plugin_json else self._entry

    def _no_plugin(self) -> PluginRefusedError:
        if self._subdirectory:
            return PluginRefusedError.invalid_manifest(Code.NO_PLUGIN_AT, path=self._subdirectory)
        return PluginRefusedError.invalid_manifest(Code.NO_PLUGIN)

    def _plugin_json(self) -> dict[str, Any]:
        if not self._has_plugin_json:
            return {}
        try:
            return self._files.json_object(MANIFEST_PATH)
        except PartSkippedError as problem:
            raise PluginRefusedError.invalid_manifest(problem.reason.code) from None

    def _plugin_name(self) -> str:
        name = self._folder_name if self._listed is None else self._listed.data["name"]
        if self._has_plugin_json:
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
            for key, option in (self._base.get("userConfig") or {}).items()
        }

    @staticmethod
    def _value(data: Mapping[str, Any], name: str) -> Any:
        """The value of a field, or of a field of ``experimental``, which Claude Code also reads at the top level."""
        inner = name.removeprefix("experimental.")
        if inner == name:
            return data.get(name)
        value = (data.get("experimental") or {}).get(inner)
        return data.get(inner) if value is None else value

    def _paths(self, name: str) -> list[str] | None:
        """The paths a field declares, checked, each once; ``None`` when it declares none."""
        paths = ManifestFields.paths(self._value(self._data, name), name)
        return None if paths is None else list(dict.fromkeys(self._path(path, name) for path in paths))

    def _entry_paths(self, name: str, kind: PartKind, fits: Callable[[str], bool] | None = None) -> list[str]:
        """The paths the marketplace's entry declares, each once. One that is missing, or that ``fits`` refuses, is a
        skipped part."""
        declared = ManifestFields.paths(self._value(self._entry, name), name) or []
        paths = dict.fromkeys(self._normal_path(path, name) for path in declared)
        return [path for path in paths if self._entry_has(path, kind, (fits or self._exists)(path))]

    def _entry_has(self, path: str, kind: PartKind, fits: bool, name: str = "") -> bool:
        if not fits:
            self._skip(kind, path or "./", Reason.of(Code.ENTRY_PATH), name)
        return fits

    def _exists(self, path: str) -> bool:
        return path in self._files or self._files.is_directory(path)

    def _is_markdown(self, path: str) -> bool:
        return path in self._files and path.endswith(".md")

    def _path(self, declared: str, name: str) -> str:
        """``declared`` as the path of something under the plugin root; empty for the root itself."""
        path = self._normal_path(declared, name)
        if not self._exists(path):
            raise PluginRefusedError.invalid_manifest(Code.PATH_MISSING, field=name, path=SafeText.clean(declared, 200))
        return path

    def _normal_path(self, declared: str, name: str) -> str:
        """``declared`` as a path under the plugin root, whether something is there or not."""
        self._check()
        normal = posixpath.normpath(declared)
        if declared.startswith("/") or normal == ".." or normal.startswith("../"):
            raise PluginRefusedError(Code.UNSAFE_FILES)
        if not ManifestFields.is_relative(declared, name):
            raise PluginRefusedError.invalid_manifest(Code.PATH_PREFIX, field=name, path=SafeText.clean(declared, 200))
        return "" if normal == "." else normal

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
        directories += declared or []
        added = self._entry_paths("skills", PartKind.SKILL, self._files.is_directory)
        # An entry for the whole repository picks its skills: several such entries may share one ``skills/``.
        is_replaced = bool(added) and self._listed is not None and self._listed.is_repository_root
        for directory in dict.fromkeys(added if is_replaced else [*directories, *added]):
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
        """The commands' files. One the marketplace's entry names again keeps the name the plugin gives it."""
        if self._entry.get("commands") is None:
            yield from self._own_command_files()
            return
        own = {item.place: item for item in self._own_command_files()}
        files = {item.path for item in own.values()}
        added = []
        for item in self._added_command_files():
            if item.path not in files:
                added.append(item)
            elif item.description and item.place in own:
                own[item.place] = item
        yield from own.values()
        yield from added

    def _own_command_files(self) -> Iterator[_Found]:
        declared = self._data.get("commands")
        if isinstance(declared, dict):
            yield from self._mapped_commands(declared)
        else:
            paths = self._paths("commands")
            yield from self._commands_at(["commands"] if paths is None else paths)

    def _added_command_files(self) -> Iterator[_Found]:
        added = self._entry["commands"]
        if isinstance(added, dict):
            yield from self._entry_commands(added)
        else:
            yield from self._commands_at(
                self._entry_paths(
                    "commands", PartKind.COMMAND, lambda path: self._is_markdown(path) or self._files.is_directory(path)
                )
            )

    def _commands_at(self, paths: Iterable[str]) -> Iterator[_Found]:
        for path in paths:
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
            yield self._mapped_command(key, path, content, description)

    def _entry_commands(self, commands: Mapping[str, Any]) -> Iterator[_Found]:
        for key, command in commands.items():
            label = SafeText.clean(f"commands.{key}", 200)
            source, content, description = ManifestFields.command(command, label)
            path = self._normal_path(source, label) if source else MARKETPLACE_PATH
            if not source or self._entry_has(path, PartKind.COMMAND, self._is_markdown(path), key):
                yield self._mapped_command(key, path, content, description)

    @staticmethod
    def _mapped_command(key: str, path: str, content: str, description: str) -> _Found:
        *namespace, name = key.split(":")
        return _Found(PartKind.COMMAND, path, tuple(namespace), name, content or None, description)

    def _agent_files(self) -> Iterator[_Found]:
        """The agents' files. One the marketplace's entry names again keeps the name the plugin gives it."""
        paths = self._paths("agents")
        if paths is None:
            own = list(self._directory_files(PartKind.AGENT, "agents"))
        else:
            own = [self._single_file(PartKind.AGENT, path, "agents") for path in paths]
        yield from own
        files = {item.path for item in own}
        for path in self._entry_paths("agents", PartKind.AGENT, self._is_markdown):
            if path not in files:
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
        self._skip_frontmatter_hooks(item.path or MANIFEST_PATH, frontmatter)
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

    def _merged(self, name: str, default: str, kind: PartKind) -> Iterator[tuple[str, dict[str, Any] | None]]:
        """What a field that merges with a default file holds: each file's path with ``None``, and each inline object
        with the path of the manifest that holds it."""
        if default in self._files:
            yield default, None
        seen = {default}
        yield from self._declared(name, seen)
        for item in self._items(self._entry, name):
            self._check()
            if isinstance(item, dict):
                yield MARKETPLACE_PATH, item
                continue
            is_bundle = name == "mcpServers" and self._is_bundle(item)
            if name == "mcpServers" and item.startswith("https://"):
                path, fits = item, is_bundle
            else:
                path = self._normal_path(item, name)
                fits = path in self._files if is_bundle else self._is_json(path)
            if self._entry_has(path, kind, fits) and path not in seen:
                seen.add(path)
                yield path, None

    @staticmethod
    def _items(data: Mapping[str, Any], name: str) -> list[Any]:
        value = data.get(name)
        if value is None:
            return []
        return value if isinstance(value, list) else [value]

    def _is_json(self, path: str) -> bool:
        return path in self._files and path.endswith(".json")

    def _declared(self, name: str, seen: set[str]) -> Iterator[tuple[str, dict[str, Any] | None]]:
        """What ``plugin.json`` holds in a field that merges with a default file, without the paths ``seen`` holds."""
        for item in self._items(self._data, name):
            self._check()
            if isinstance(item, dict):
                yield MANIFEST_PATH, item
            elif not isinstance(item, str):
                raise PluginRefusedError.invalid_manifest(Code.FIELD_PATH, field=name)
            else:
                bundle = name == "mcpServers" and self._is_bundle(item)
                path = item if bundle and item.startswith("https://") else self._path(item, name)
                if not bundle and not self._is_json(path):
                    raise PluginRefusedError.invalid_manifest(
                        Code.PATH_NOT_JSON, field=name, path=SafeText.clean(item, 200)
                    )
                if path not in seen:
                    seen.add(path)
                    yield path, None

    @staticmethod
    def _is_bundle(path: str) -> bool:
        return path.endswith((".mcpb", ".dxt"))

    def _hooks(self) -> Iterator[Part]:
        options = self._base.get("userConfig") or {}
        count = 0
        for path, declared in self._declared_hooks():
            self._check()
            try:
                hook = PluginHook.read(declared, options, SafeText.safe)
                if count == settings.MAX_HOOKS:
                    raise PartSkippedError(Code.HOOK_LIMIT, max=settings.MAX_HOOKS)
            except PartSkippedError as problem:
                self._skip(PartKind.HOOKS, path, problem.reason, declared.event)
                continue
            count += 1
            yield Part(PartKind.HOOKS, hook.event, path, hook=hook)

    def _declared_hooks(self) -> Iterator[tuple[str, DeclaredHook]]:
        """Each handler with the file that declares it. A file that isn't valid is one skipped part."""
        for path, inline in self._merged("hooks", "hooks/hooks.json", PartKind.HOOKS):
            try:
                if inline is None:
                    handlers = HooksFile.declared(self._files.json_object(path))
                else:
                    handlers = HooksFile.inline(inline)
            except PartSkippedError as problem:
                self._skip(PartKind.HOOKS, path, problem.reason)
                continue
            for handler in handlers:
                yield path, handler

    def _skip_frontmatter_hooks(self, path: str, frontmatter: Mapping[str, Any]) -> None:
        if (hooks := frontmatter.get("hooks")) is None:
            return
        try:
            events = [declared.event for declared in HooksFile.handlers(hooks)]
        except PartSkippedError:
            events = [""]
        for event in events:
            self._skip(PartKind.HOOKS, path, Reason.of(Code.HOOK_FRONTMATTER), event)

    @property
    def own_hook_paths(self) -> frozenset[str]:
        """The files that the plugin's own fields read hooks from, once :meth:`read` has read ``plugin.json``."""
        declared = (path for path, _inline in self._declared("hooks", set()))
        return frozenset({"hooks/hooks.json", *declared})

    def _mcp_servers(self) -> Iterator[Part]:
        servers: dict[str, tuple[str, Any]] = {}
        for path, inline in self._merged("mcpServers", ".mcp.json", PartKind.MCP_SERVER):
            if self._is_bundle(path):
                self._skip(PartKind.MCP_SERVER, path, Reason.of(Code.MCP_TRANSPORT))
                continue
            try:
                entries = self._servers(self._files.json_object(path) if inline is None else inline)
            except PartSkippedError as problem:
                self._skip(PartKind.MCP_SERVER, path, problem.reason)
                continue
            servers |= {name: (path, server) for name, server in entries.items()}
        options = self._base.get("userConfig") or {}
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
        for path, inline in self._merged("lspServers", ".lsp.json", PartKind.LSP_SERVER):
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
            for path in dict.fromkeys([*paths, *self._entry_paths(name, kind)]):
                shown = path if path in self._files else f"{path or '.'}/"
                self._skip(kind, shown, Reason.of(code))
        self._skip_monitors()
        holder = MANIFEST_PATH if self._has_plugin_json else MARKETPLACE_PATH
        for channel in self._base.get("channels") or []:
            self._skip(PartKind.CHANNEL, holder, Reason.of(Code.CHANNELS), channel["server"])
        if self._files.is_directory("bin"):
            self._skip(PartKind.BIN, "bin/", Reason.of(Code.BIN))

    def _skip_monitors(self) -> None:
        name = "experimental.monitors"
        value = self._value(self._data, name)
        if value is None:
            paths = ["monitors/"] if self._files.is_directory("monitors") else []
        elif isinstance(value, list):
            ManifestFields.monitors(value, name)
            paths = [MANIFEST_PATH] if value else []
        else:
            paths = self._paths(name) or []
        added = self._value(self._entry, name)
        if isinstance(added, list):
            paths += [MARKETPLACE_PATH] if added else []
        else:
            paths += self._entry_paths(name, PartKind.MONITORS)
        for path in {path.rstrip("/"): path for path in reversed(paths)}.values():
            self._skip(PartKind.MONITORS, path, Reason.of(Code.MONITORS))
