"""Reads a marketplace's ``marketplace.json``, and what DAIV makes of each plugin it lists.

The format is Claude Code's: https://code.claude.com/docs/en/plugins/marketplace-reference. A problem outside the
``plugins`` entries refuses the marketplace; one in an entry makes that entry unusable, and the others stay listed.
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import math
import posixpath
import re
from collections import Counter
from dataclasses import dataclass, replace
from enum import StrEnum
from functools import cached_property
from typing import TYPE_CHECKING, Any, Self
from urllib.parse import urlsplit

from plugins.manifest import PLUGIN_NAME_MAX_LENGTH, JsonObject, ListedManifest, ManifestFields, SafeText
from plugins.reasons import Code, PartSkippedError, PluginRefusedError, Reason
from plugins.sources import ArchiveSource, GitSource

if TYPE_CHECKING:
    from collections.abc import Mapping

    from codebase.clients.addresses import PlatformAddresses
    from plugins.models import Plugin


class ListedName:
    """The names Claude Code accepts for a marketplace and its plugins."""

    _NAME = re.compile(r"(?!.*\.\.)[A-Za-z0-9][A-Za-z0-9._-]*")

    @classmethod
    def check(cls, name: str) -> None:
        """Raises :class:`PluginRefusedError` for a name Claude Code can't install from, or DAIV can't store."""
        if not cls._NAME.fullmatch(name):
            raise PluginRefusedError.invalid_manifest(Code.BAD_NAME, name=SafeText.clean(name, 200))
        if len(name) > PLUGIN_NAME_MAX_LENGTH:
            raise PluginRefusedError.invalid_manifest(Code.NAME_LENGTH, max=PLUGIN_NAME_MAX_LENGTH)


class ReservedNames:
    """The marketplace names Claude Code keeps for Anthropic's own repositories, or for nobody."""

    ANTHROPIC = frozenset({
        "agent-skills",
        "anthropic-agent-skills",
        "anthropic-marketplace",
        "anthropic-plugin-directory",
        "anthropic-plugins",
        "claude-code-marketplace",
        "claude-code-plugins",
        "claude-community",
        "claude-for-financial-services",
        "claude-for-legal",
        "claude-plugin-directory",
        "claude-plugins-community",
        "claude-plugins-official",
        "claude-tag-plugins",
        "financial-services-plugins",
        "first-party-plugins",
        "healthcare",
        "knowledge-work-plugins",
        "life-sciences",
    })
    # The second group holds the names every JavaScript object has.
    NOBODY = frozenset({
        *("inline", "builtin", "skills-dir", "synced", "claude-plugin-test"),
        *("constructor", "hasownproperty", "isprototypeof", "propertyisenumerable"),
        *("tolocalestring", "tostring", "valueof"),
    })
    # The whole path: git sends github.com/anthropics/../owner/repo as github.com/owner/repo.
    _ANTHROPICS_REPOSITORY = re.compile(r"github\.com/anthropics/[a-z0-9._-]+", re.IGNORECASE)
    _IMITATIONS = re.compile(
        r"^claudeai-"
        r"|official[^a-z0-9]*(anthropic|claude)"
        r"|(anthropic|claude)[^a-z0-9]*official"
        r"|^(anthropic|claude)[^a-z0-9]*(marketplace|plugins|official)"
    )

    @classmethod
    def refuses(cls, name: str, source: GitSource) -> bool:
        """Whether a marketplace at ``source`` may not call itself ``name``."""
        plain = name.lower().rstrip(".").replace(".", "-")
        if plain in cls.ANTHROPIC:
            return not cls._ANTHROPICS_REPOSITORY.fullmatch(source.repository)
        return plain in cls.NOBODY or bool(cls._IMITATIONS.search(plain))


@dataclass(frozen=True)
class Entry:
    """One plugin a marketplace lists, as far as its entry is readable.

    Args:
        position: Its place in the file, from 1.
        name: Its name; empty when the entry has none Claude Code can use.
        problem: Why DAIV can't install it, if it can't.
        folder: Its folder in the marketplace's own repository; ``None`` when it lives elsewhere.
        data: The entry's fields, as Claude Code reads them.
    """

    position: int
    name: str
    description: str = ""
    category: str = ""
    version: str = ""
    author: str = ""
    tags: tuple[str, ...] = ()
    problem: Reason | None = None
    folder: str | None = None
    data: Mapping[str, Any] = dataclasses.field(default_factory=dict, repr=False, compare=False)

    @property
    def digest(self) -> str:
        """The SHA-384 of what the entry says, whatever the way it writes a folder of the marketplace's repository."""
        fields = dict(self.data) if self.folder is None else {**self.data, "source": f"./{self.folder}"}
        return hashlib.sha384(json.dumps(fields, sort_keys=True).encode()).hexdigest()

    @property
    def manifest(self) -> ListedManifest:
        """What the entry adds to the plugin's own manifest."""
        return ListedManifest(self.data, is_repository_root=self.folder == "")

    def source(self, marketplace: GitSource, platform: PlatformAddresses) -> GitSource | ArchiveSource:
        """Where a usable entry's plugin is fetched from, in a listing read from ``marketplace``, while
        ``platform`` is connected.

        Raises :class:`PluginRefusedError` for a source DAIV can't fetch.
        """
        if self.folder is not None:
            return self._git(marketplace.url, marketplace.ref, self.folder, platform)
        fields = self.data["source"]
        kind = fields["source"]
        if kind == "archive":
            return ArchiveSource.parse(fields["url"], fields["sha256"])
        url = fields["repo"] if kind == "github" else fields["url"]
        if kind != "url" and EntryReader.REPOSITORY.fullmatch(url):
            url = GitSource.github_url(url)
        path = fields["path"] if kind == "git-subdir" else ""
        return self._git(url, fields.get("sha") or fields.get("ref") or "", path, platform)

    @staticmethod
    def _git(url: str, ref: str, path: str, platform: PlatformAddresses) -> GitSource:
        try:
            return GitSource.parse(url, ref, path, platform=platform)
        except PluginRefusedError as refused:
            if refused.reason.code != Code.NOT_FOUND:
                raise
            source = GitSource.parse(url, "", path, platform=platform)
            raise PluginRefusedError(Code.ENTRY_NOT_FOUND, source=source.label) from None

    @property
    def category_key(self) -> str:
        """The category whatever its case, or :attr:`Listing.NO_CATEGORY`."""
        return self.category.casefold() or Listing.NO_CATEGORY

    def matches(self, needle: str) -> bool:
        """Whether the casefolded ``needle`` is in what the listing is searched by."""
        return any(needle in text.casefold() for text in (self.name, self.description, self.category, *self.tags))


class EntryReader:
    """Reads one entry of ``plugins``.

    Args:
        data: The entry.
        position: Its place in the file, from 1.
        plugin_root: The folder the marketplace says bare source names are in, if it does.
    """

    REPOSITORY = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]*/[A-Za-z0-9._-]+")
    # Claude Code installs an entry that holds another type in these.
    _IGNORED_UNLESS_OBJECT = frozenset({"metadata", "engines", "experimental"})

    def __init__(self, data: Any, position: int, *, plugin_root: str) -> None:
        self._data: Mapping[str, Any] = data if isinstance(data, dict) else {}
        self._is_object = isinstance(data, dict)
        self._position = position
        self._plugin_root = plugin_root

    def read(self) -> Entry:
        author = self._data.get("author")
        tags = self._data.get("tags")
        return Entry(
            position=self._position,
            name=self._name(),
            description=self._text("description"),
            category=self._text("category", 100),
            version=self._text("version", 100),
            author=self._shown(author.get("name") if isinstance(author, dict) else author, 200),
            tags=tuple(tag for tag in tags if isinstance(tag, str)) if isinstance(tags, list) else (),
            problem=self._problem(),
            folder=self._folder(),
            data=self._fields(),
        )

    def _name(self) -> str:
        name = self._data.get("name")
        if not isinstance(name, str):
            return ""
        try:
            ListedName.check(name)
        except PluginRefusedError:
            return ""
        return name

    def _text(self, field: str, limit: int | None = None) -> str:
        return self._shown(self._data.get(field), limit)

    @staticmethod
    def _shown(value: Any, limit: int | None) -> str:
        return SafeText.clean(value, limit) if isinstance(value, str) else ""

    def _problem(self) -> Reason | None:
        source = self._data.get("source")
        fields = source if isinstance(source, dict) else {}
        kind = fields.get("source")
        if kind == "command":
            return Reason.of(Code.ENTRY_COMMAND)
        if kind == "npm":
            return Reason.of(Code.ENTRY_NPM)
        try:
            self._check_fields()
            self._check_source(source)
        except PluginRefusedError as refused:
            return Reason.of(Code.ENTRY_INVALID, problem=refused.reason.params["problem"])
        if isinstance(source, str) and self._escapes(source):
            return Reason.of(Code.ENTRY_ESCAPES)
        if kind == "archive":
            if self._data.get("headers") or self._data.get("headersHelper"):
                return Reason.of(Code.ENTRY_ARCHIVE_HEADERS)
            if fields.get("sha256") is None:
                return Reason.of(Code.ENTRY_ARCHIVE_DIGEST)
        return None

    def _check_fields(self) -> None:
        if not self._is_object:
            raise PluginRefusedError.invalid_manifest(Code.FIELD_OBJECT, field=f"plugins[{self._position - 1}]")
        ListedName.check(ManifestFields.string(self._data, "name", required=True))
        fields = self._fields()
        ManifestFields.check(fields)
        ManifestFields.homepage(fields)
        ManifestFields.check_parts(fields)
        ManifestFields.string(self._data, "category")
        ManifestFields.strings(self._data, "tags")
        ManifestFields.boolean(self._data, "strict")

    def _fields(self) -> dict[str, Any]:
        return {
            name: value
            for name, value in self._data.items()
            if name not in self._IGNORED_UNLESS_OBJECT or isinstance(value, dict)
        }

    def _check_source(self, source: Any) -> None:
        if isinstance(source, str):
            self._check_path(source)
            return
        if source is None:
            raise PluginRefusedError.invalid_manifest(Code.FIELD_MISSING, field="source")
        ManifestFields.is_object(source, "source")
        match self._required(source, "source"):
            case "github":
                self._expect(bool(self.REPOSITORY.fullmatch(self._required(source, "repo"))), "repo")
            case "url":
                self._required(source, "url")
            case "git-subdir":
                self._required(source, "url")
                self._expect(".." not in self._required(source, "path"), "path")
            case "archive":
                self._check_archive(source)
                return
            case _:
                self._expect(is_valid=False, field="source")
        ManifestFields.string(source, "ref", label="source.ref")
        sha = ManifestFields.string(source, "sha", label="source.sha")
        self._expect(source.get("sha") is None or bool(GitSource.COMMIT.fullmatch(sha)), "sha")

    def _check_archive(self, source: Mapping[str, Any]) -> None:
        self._expect(self._is_https(self._required(source, "url")), "url")
        digest = ManifestFields.string(source, "sha256", label="source.sha256")
        self._expect(source.get("sha256") is None or ArchiveSource.is_sha256(digest), "sha256")
        if self._data.get("headers") is not None:
            ManifestFields.is_object(self._data["headers"], "headers")
        ManifestFields.string(self._data, "headersHelper")

    def _check_path(self, path: str) -> None:
        if self._escapes(path):
            return
        if ".." in path or "\\" in path or not path:
            raise PluginRefusedError.invalid_manifest(Code.FIELD_VALUE, field="source")
        if not (path == "." or path.startswith("./") or self._is_bare(path)):
            raise PluginRefusedError.invalid_manifest(Code.PATH_PREFIX, field="source", path=SafeText.clean(path, 200))

    def _is_bare(self, path: str) -> bool:
        """Whether ``path`` is a name in the marketplace's plugin folder."""
        return bool(self._plugin_root) and "/" not in path and path not in ("", ".")

    def _escapes(self, path: str) -> bool:
        """Whether ``path`` leads outside the marketplace's repository."""
        resolved = self._resolved(path)
        return f"{resolved}/".startswith("../") or (self._is_bare(path) and resolved.startswith("/"))

    def _resolved(self, path: str) -> str:
        return posixpath.normpath(posixpath.join(self._plugin_root, path) if self._is_bare(path) else path)

    def _folder(self) -> str | None:
        path = self._data.get("source")
        if not isinstance(path, str):
            return None
        folder = self._resolved(path)
        return "" if folder == "." else folder

    @staticmethod
    def _required(source: Mapping[str, Any], field: str) -> str:
        return ManifestFields.string(source, field, label=f"source.{field}", required=True)

    @staticmethod
    def _expect(is_valid: bool, field: str) -> None:
        if not is_valid:
            raise PluginRefusedError.invalid_manifest(Code.FIELD_VALUE, field=f"source.{field}")

    @staticmethod
    def _is_https(url: str) -> bool:
        try:
            parts = urlsplit(url)
        except ValueError:
            return False
        return parts.scheme == "https" and bool(parts.hostname)


class NoEntry(StrEnum):
    """Why a name that a marketplace once listed leads to no entry of its listing."""

    UNLISTED = "unlisted"
    ENDED = "ended"
    NOWHERE = "nowhere"


class Listing:
    """What a marketplace lists.

    Args:
        document: Its ``marketplace.json``, as :meth:`read` gave it.
    """

    # A category's own value is casefolded, so it never holds a capital.
    NO_CATEGORY = "NONE"
    # The marketplace's page reads and sorts every entry on every view.
    MAX_ENTRIES = 10_000

    def __init__(self, document: Mapping[str, Any]) -> None:
        self.document = document

    @classmethod
    def read(cls, content: bytes) -> Self:
        """The listing a ``marketplace.json`` holds, safe to store.

        Raises :class:`PluginRefusedError` when it breaks Claude Code's format outside its entries.
        """
        try:
            document = cls._storable(JsonObject.parse(content))
            cls._check(document)
        except PartSkippedError as problem:
            raise PluginRefusedError.invalid_marketplace(problem.reason.code) from None
        except RecursionError:
            raise PluginRefusedError.invalid_marketplace(Code.NOT_JSON) from None
        except PluginRefusedError as refused:
            raise PluginRefusedError(Code.INVALID_MARKETPLACE, problem=refused.reason.params["problem"]) from None
        return cls(document)

    @classmethod
    def _storable(cls, value: Any) -> Any:
        """``value`` without what Postgres can't hold in JSON.

        Raises :class:`PartSkippedError` for a number too large for JSON's readers to agree on.
        """
        match value:
            case str():
                return SafeText.safe(value)
            case dict():
                return {SafeText.safe(key): cls._storable(item) for key, item in value.items()}
            case list():
                return [cls._storable(item) for item in value]
            case float() if not math.isfinite(value):
                raise PartSkippedError(Code.NOT_JSON)
        return value

    @staticmethod
    def _check(document: Mapping[str, Any]) -> None:
        ListedName.check(ManifestFields.string(document, "name", required=True))
        if (owner := document.get("owner")) is None:
            raise PluginRefusedError.invalid_manifest(Code.FIELD_MISSING, field="owner")
        ManifestFields.is_object(owner, "owner")
        ManifestFields.string(owner, "name", label="owner.name", required=True)
        for field in ("email", "url"):
            ManifestFields.string(owner, field, label=f"owner.{field}")
        for field in ("description", "version"):
            ManifestFields.string(document, field)
        if (metadata := document.get("metadata")) is not None:
            ManifestFields.is_object(metadata, "metadata")
            for field in ("description", "version", "pluginRoot"):
                ManifestFields.string(metadata, field, label=f"metadata.{field}")
        ManifestFields.boolean(document, "forceRemoveDeletedPlugins")
        ManifestFields.strings(document, "allowCrossMarketplaceDependenciesOn")
        if document.get("plugins") is None:
            raise PluginRefusedError.invalid_manifest(Code.FIELD_MISSING, field="plugins")
        if len(ManifestFields.entries(document, "plugins")) > Listing.MAX_ENTRIES:
            raise PluginRefusedError.invalid_manifest(Code.LISTING_LENGTH, max=Listing.MAX_ENTRIES)

    @property
    def name(self) -> str:
        return self.document["name"]

    @property
    def description(self) -> str:
        metadata = self.document.get("metadata") or {}
        return SafeText.clean(self.document.get("description") or metadata.get("description") or "")

    @property
    def plugin_count(self) -> int:
        return len(self.document["plugins"])

    @cached_property
    def entries(self) -> list[Entry]:
        """Every entry, by name whatever its case and the nameless last. Claude Code installs the first of a name."""
        plugin_root = (self.document.get("metadata") or {}).get("pluginRoot") or ""
        entries = []
        names = set()
        for position, data in enumerate(self.document["plugins"], start=1):
            entry = EntryReader(data, position, plugin_root=plugin_root).read()
            if entry.name in names and entry.problem is None:
                entry = replace(entry, problem=Reason.of(Code.ENTRY_NAME_TAKEN))
            if entry.name:
                names.add(entry.name)
            entries.append(entry)
        return sorted(entries, key=lambda entry: (not entry.name, entry.name.casefold(), entry.position))

    @cached_property
    def by_name(self) -> dict[str, Entry]:
        """The entry each name stands for: the first that has it."""
        return {entry.name: entry for entry in reversed(self.entries) if entry.name}

    def entry_of(self, name: str) -> Entry | NoEntry:
        """The entry that ``name``, one a plugin was installed from, leads to now, through ``renames`` if it must."""
        renames = self._renames or {}
        followed = set()
        while name not in self.by_name:
            if name not in renames:
                return NoEntry.NOWHERE if followed else NoEntry.UNLISTED
            if name in followed:
                return NoEntry.NOWHERE
            followed.add(name)
            target = renames[name]
            if target is None:
                return NoEntry.ENDED
            if not isinstance(target, str):
                return NoEntry.NOWHERE
            name = target
        return self.by_name[name]

    def entry_for(self, plugin: Plugin, name: str) -> Entry | NoEntry:
        """The entry of ``plugin``, installed from the one named ``name``. Once the listing has nothing of that name,
        the one a refresh last found it under."""
        entry = self.entry_of(name)
        if entry is NoEntry.UNLISTED and plugin.found_entry:
            return self.entry_of(plugin.found_entry)
        return entry

    @property
    def _renames(self) -> Mapping[str, Any] | None:
        """Its ``renames``; ``None`` when Claude Code couldn't read them."""
        renames = self.document.get("renames", {})
        return renames if isinstance(renames, dict) else None

    @property
    def asks_for_removals(self) -> bool:
        """Whether it asks to remove an installed plugin that it stops listing."""
        return self.document.get("forceRemoveDeletedPlugins") is True

    def removes(self, dropped: NoEntry) -> bool:
        """Whether an installed plugin whose name leads to ``dropped`` is to be removed: never while a broken
        ``renames``, or an entry without a usable name, may hide where it went."""
        if not self.asks_for_removals:
            return False
        if dropped is NoEntry.UNLISTED:
            return self._renames is not None and all(entry.name for entry in self.entries)
        return dropped is NoEntry.ENDED

    @property
    def unusable_count(self) -> int:
        return sum(entry.problem is not None for entry in self.entries)

    @cached_property
    def categories(self) -> list[tuple[str, str, int]]:
        """Each category's value for the filter, its most used spelling and its number of plugins, the largest first.
        The entries without one come last, under :attr:`NO_CATEGORY`; empty when no entry has a category."""
        spellings: dict[str, Counter[str]] = {}
        for entry in self.entries:
            spellings.setdefault(entry.category_key, Counter())[entry.category] += 1
        uncategorized = spellings.pop(self.NO_CATEGORY, None)
        if not spellings:
            return []
        rows = [(key, counts.most_common(1)[0][0], counts.total()) for key, counts in spellings.items()]
        rows.sort(key=lambda row: (-row[2], row[0]))
        return [*rows, (self.NO_CATEGORY, "", uncategorized.total())] if uncategorized else rows

    def search(self, query: str, category: str = "") -> list[Entry]:
        """The entries that hold ``query``, whatever its case, in the category ``category`` is the value of."""
        needle = query.strip().casefold()
        return [
            entry
            for entry in self.entries
            if (not category or entry.category_key == category) and (not needle or entry.matches(needle))
        ]
