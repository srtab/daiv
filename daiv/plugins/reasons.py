from __future__ import annotations

from collections.abc import Mapping  # noqa: TC003
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

from django.template.defaultfilters import capfirst, filesizeformat
from django.utils.formats import number_format
from django.utils.translation import gettext, ngettext_lazy
from django.utils.translation import gettext_lazy as _

from plugins.conf import settings


class Code(StrEnum):
    URL_CREDENTIALS = "url_credentials"
    PLATFORM_URL_CREDENTIALS = "platform_url_credentials"
    UNSUPPORTED_SOURCE = "unsupported_source"
    NOT_FOUND = "not_found"
    PLATFORM_ACCESS = "platform_access"
    DIGEST_MISMATCH = "digest_mismatch"
    TOO_LARGE = "too_large"
    TIME_LIMIT = "time_limit"
    UNSAFE_FILES = "unsafe_files"
    INVALID_MANIFEST = "invalid_manifest"
    NAME_TAKEN = "name_taken"
    LIMIT_REACHED = "limit_reached"
    GLOBAL_NAME_TAKEN = "global_name_taken"
    GLOBAL_LIMIT_REACHED = "global_limit_reached"
    ACCOUNT_INACTIVE = "account_inactive"
    REVIEW_EXPIRED = "review_expired"
    OPTION_VALUES = "option_values"
    FETCH_RUNNING = "fetch_running"
    INTERRUPTED = "interrupted"
    CANCELLED = "cancelled"

    NO_PLUGIN = "no_plugin"
    NO_PLUGIN_AT = "no_plugin_at"
    NOT_UTF8 = "not_utf8"
    NOT_JSON = "not_json"
    NOT_OBJECT = "not_object"
    FIELD_MISSING = "field_missing"
    FIELD_STRING = "field_string"
    FIELD_BOOLEAN = "field_boolean"
    FIELD_NUMBER = "field_number"
    FIELD_OBJECT = "field_object"
    FIELD_LIST = "field_list"
    FIELD_STRINGS = "field_strings"
    FIELD_PATH = "field_path"
    FIELD_VALUE = "field_value"
    FIELD_URL = "field_url"
    FIELD_LENGTH = "field_length"
    FIELD_UNKNOWN = "field_unknown"
    PATH_PREFIX = "path_prefix"
    PATH_MISSING = "path_missing"
    PATH_NOT_DIRECTORY = "path_not_directory"
    PATH_NOT_MARKDOWN = "path_not_markdown"
    PATH_NOT_JSON = "path_not_json"
    COMMAND_SOURCE = "command_source"
    OPTION_KEY = "option_key"
    BAD_NAME = "bad_name"
    NAME_LENGTH = "name_length"
    NAME_CHANGED = "name_changed"
    FRONTMATTER_YAML = "frontmatter_yaml"
    FRONTMATTER_TYPE = "frontmatter_type"
    FRONTMATTER_SIZE = "frontmatter_size"
    NAME_CLASH = "name_clash"
    MCP_NO_TYPE = "mcp_no_type"

    HOOKS = "hooks"
    HOOK_EVENT = "hook_event"
    HOOK_TYPE = "hook_type"
    HOOK_ASYNC = "hook_async"
    HOOK_SHELL = "hook_shell"
    HOOK_MATCHER_COST = "hook_matcher_cost"
    HOOK_MATCHER = "hook_matcher"
    HOOK_SHELL_OPTION = "hook_shell_option"
    HOOK_SENSITIVE_OPTION = "hook_sensitive_option"
    HOOK_CONDITION = "hook_condition"
    HOOK_LIMIT = "hook_limit"
    HOOK_FRONTMATTER = "hook_frontmatter"
    HOOK_ENTRY = "hook_entry"
    MCP_TRANSPORT = "mcp_transport"
    MCP_SERVERS = "mcp_servers"
    MCP_VARIABLE = "mcp_variable"
    MCP_HEADERS_HELPER = "mcp_headers_helper"
    MCP_ADDRESS = "mcp_address"
    AGENTS = "agents"
    LSP_SERVERS = "lsp_servers"
    OUTPUT_STYLES = "output_styles"
    THEMES = "themes"
    MONITORS = "monitors"
    WORKFLOWS = "workflows"
    CHANNELS = "channels"
    BIN = "bin"

    NOT_ADMIN = "not_admin"
    MARKETPLACE_LIMIT_REACHED = "marketplace_limit_reached"
    MARKETPLACE_TOO_LARGE = "marketplace_too_large"
    NO_MARKETPLACE = "no_marketplace"
    INVALID_MARKETPLACE = "invalid_marketplace"
    RESERVED_NAME = "reserved_name"
    MARKETPLACE_NAME_TAKEN = "marketplace_name_taken"
    MARKETPLACE_RENAMED = "marketplace_renamed"
    MARKETPLACE_INTERRUPTED = "marketplace_interrupted"
    DOCUMENT_SIZE = "document_size"
    LISTING_LENGTH = "listing_length"

    ENTRY_COMMAND = "entry_command"
    ENTRY_NPM = "entry_npm"
    ENTRY_ARCHIVE_HEADERS = "entry_archive_headers"
    ENTRY_ARCHIVE_DIGEST = "entry_archive_digest"
    ENTRY_INVALID = "entry_invalid"
    ENTRY_NAME_TAKEN = "entry_name_taken"
    ENTRY_ESCAPES = "entry_escapes"

    INSTALL_NOT_ADMIN = "install_not_admin"
    ENTRY_NOT_FOUND = "entry_not_found"
    CONFLICTING_MANIFESTS = "conflicting_manifests"
    ENTRY_GONE = "entry_gone"
    MARKETPLACE_GONE = "marketplace_gone"
    ENTRY_PATH = "entry_path"


_TEXTS = {
    Code.URL_CREDENTIALS: _("Remove the user name and password."),
    Code.PLATFORM_URL_CREDENTIALS: _("Remove the user name and password. DAIV uses its own access to %(host)s."),
    Code.UNSUPPORTED_SOURCE: _("Use a git repository URL, or an https archive with its SHA-256."),
    Code.NOT_FOUND: _("Not found. Check the URL, or ask for access to the repository."),
    Code.PLATFORM_ACCESS: _("DAIV couldn’t fetch with its access to %(host)s; ask an admin."),
    Code.DIGEST_MISMATCH: _("The archive’s SHA-256 doesn’t match the one you gave."),
    Code.TOO_LARGE: _("It’s larger than %(size)s or %(files)s files, the most a plugin may hold."),
    Code.TIME_LIMIT: ngettext_lazy(
        "The fetch took longer than %(seconds)d second. Try again, or ask an admin to raise the limit.",
        "The fetch took longer than %(seconds)d seconds. Try again, or ask an admin to raise the limit.",
        "seconds",
    ),
    Code.UNSAFE_FILES: _("It holds a link, a special file, or a path that leads outside the plugin’s folder."),
    Code.INVALID_MANIFEST: _("Its plugin.json isn’t valid: %(problem)s."),
    Code.NAME_TAKEN: _("You already have a plugin named %(name)s."),
    Code.LIMIT_REACHED: ngettext_lazy(
        "You have %(max)d plugin, the most allowed. Remove it first.",
        "You have %(max)d plugins, the most allowed. Remove one first.",
        "max",
    ),
    Code.GLOBAL_NAME_TAKEN: _("A global plugin named %(name)s is already installed."),
    Code.GLOBAL_LIMIT_REACHED: ngettext_lazy(
        "The instance has %(max)d global plugin, the most allowed. Remove it first.",
        "The instance has %(max)d global plugins, the most allowed. Remove one first.",
        "max",
    ),
    Code.ACCOUNT_INACTIVE: _("Your account is inactive."),
    Code.REVIEW_EXPIRED: _("This review expired. Fetch the plugin again."),
    Code.OPTION_VALUES: _("It needs a value for “%(option)s”. Fetch the plugin again."),
    Code.FETCH_RUNNING: _("DAIV is still fetching another plugin or marketplace for you. Try again when it finishes."),
    Code.INTERRUPTED: _("DAIV couldn’t finish the fetch. Fetch the plugin again."),
    Code.CANCELLED: _("The fetch was cancelled."),
    Code.NO_PLUGIN: _("no plugin found in the repository"),
    Code.NO_PLUGIN_AT: _("no plugin found at %(path)s"),
    Code.NOT_UTF8: _("it isn’t UTF-8 text"),
    Code.NOT_JSON: _("it isn’t valid JSON"),
    Code.NOT_OBJECT: _("it must hold a JSON object"),
    Code.FIELD_MISSING: _("“%(field)s” is missing"),
    Code.FIELD_STRING: _("“%(field)s” must be a string"),
    Code.FIELD_BOOLEAN: _("“%(field)s” must be true or false"),
    Code.FIELD_NUMBER: _("“%(field)s” must be a number"),
    Code.FIELD_OBJECT: _("“%(field)s” must be an object"),
    Code.FIELD_LIST: _("“%(field)s” must be a list"),
    Code.FIELD_STRINGS: _("“%(field)s” must be a list of strings"),
    Code.FIELD_PATH: _("“%(field)s” must be a path or a list of paths"),
    Code.FIELD_VALUE: _("“%(field)s” has a value Claude Code doesn’t accept"),
    Code.FIELD_URL: _("“%(field)s” must be a URL"),
    Code.FIELD_LENGTH: ngettext_lazy(
        "“%(field)s” is longer than %(max)d character", "“%(field)s” is longer than %(max)d characters", "max"
    ),
    Code.FIELD_UNKNOWN: _("“%(field)s” isn’t a field Claude Code knows"),
    Code.PATH_PREFIX: _("the path %(path)s in “%(field)s” must start with ./"),
    Code.PATH_MISSING: _("the path %(path)s in “%(field)s” doesn’t exist"),
    Code.PATH_NOT_DIRECTORY: _("the path %(path)s in “%(field)s” isn’t a directory"),
    Code.PATH_NOT_MARKDOWN: _("the path %(path)s in “%(field)s” isn’t a .md file"),
    Code.PATH_NOT_JSON: _("the path %(path)s in “%(field)s” isn’t a .json file"),
    Code.COMMAND_SOURCE: _("“%(field)s” must set either source or content"),
    Code.OPTION_KEY: _("the option key “%(key)s” may hold only letters, digits and underscores"),
    Code.BAD_NAME: _("the name “%(name)s” holds a space or a character that Claude Code doesn’t allow"),
    Code.NAME_LENGTH: ngettext_lazy(
        "the name is longer than %(max)d character", "the name is longer than %(max)d characters", "max"
    ),
    Code.NAME_CHANGED: _("the plugin’s name changed from %(old)s to %(new)s"),
    Code.FRONTMATTER_YAML: _("Its frontmatter isn’t valid YAML"),
    Code.FRONTMATTER_TYPE: _("Its frontmatter isn’t a list of fields"),
    Code.FRONTMATTER_SIZE: _("Its frontmatter is larger than %(size)s"),
    Code.NAME_CLASH: _("Another part is already named %(name)s"),
    Code.MCP_NO_TYPE: _("It has a URL but no type"),
    Code.HOOKS: _("DAIV doesn’t run hooks"),
    Code.HOOK_EVENT: _("DAIV doesn’t run %(event)s hooks"),
    Code.HOOK_TYPE: _("DAIV runs only command hooks"),
    Code.HOOK_ASYNC: _("DAIV doesn’t run hooks in the background"),
    Code.HOOK_SHELL: _("DAIV doesn’t run a hook that asks for a shell other than Bash"),
    Code.HOOK_MATCHER_COST: _(
        "Its matcher is too long, repeats a part a set number of times, or repeats too many groups"
    ),
    Code.HOOK_MATCHER: _("Its matcher isn’t a valid pattern"),
    Code.HOOK_SHELL_OPTION: _("It names an option in a shell command, which Claude Code refuses too"),
    Code.HOOK_SENSITIVE_OPTION: _("It uses the sensitive option “%(option)s”, which DAIV gives no hook"),
    Code.HOOK_CONDITION: _("It sets “if”, and Claude Code never runs a %(event)s hook that does"),
    Code.HOOK_LIMIT: ngettext_lazy("A plugin may run only %(max)d hook", "A plugin may run only %(max)d hooks", "max"),
    Code.HOOK_FRONTMATTER: _("DAIV doesn’t run hooks from the frontmatter of a skill, a command or an agent"),
    Code.HOOK_ENTRY: _("Its marketplace entry declares it, and DAIV can’t use that entry now"),
    Code.MCP_TRANSPORT: _("Only HTTP and SSE MCP servers are supported"),
    Code.MCP_SERVERS: _("DAIV doesn’t load MCP servers from plugins yet"),
    Code.MCP_VARIABLE: _("Uses ${%(name)s}, which DAIV doesn’t fill"),
    Code.MCP_HEADERS_HELPER: _("DAIV doesn’t run header helpers"),
    Code.MCP_ADDRESS: _("Connects only to public addresses"),
    Code.AGENTS: _("DAIV doesn’t load agents yet"),
    Code.LSP_SERVERS: _("DAIV doesn’t support LSP servers"),
    Code.OUTPUT_STYLES: _("DAIV doesn’t support output styles"),
    Code.THEMES: _("DAIV doesn’t support themes"),
    Code.MONITORS: _("DAIV doesn’t support monitors"),
    Code.WORKFLOWS: _("DAIV doesn’t support workflows"),
    Code.CHANNELS: _("DAIV doesn’t support channels"),
    Code.BIN: _("DAIV doesn’t support bin/"),
    Code.NOT_ADMIN: _("Only admins can add marketplaces."),
    Code.MARKETPLACE_LIMIT_REACHED: ngettext_lazy(
        "The instance has %(max)d marketplace, the most allowed. Remove it first.",
        "The instance has %(max)d marketplaces, the most allowed. Remove one first.",
        "max",
    ),
    Code.MARKETPLACE_TOO_LARGE: _("It’s larger than %(size)s or %(files)s files, the most a marketplace may hold."),
    Code.NO_MARKETPLACE: _(
        "It has no .claude-plugin/marketplace.json, so it isn’t a marketplace. If it’s a single plugin, use Install "
        "plugin."
    ),
    Code.INVALID_MARKETPLACE: _("Its marketplace.json isn’t valid: %(problem)s."),
    Code.RESERVED_NAME: _("Claude Code reserves the name %(name)s, so this repository can’t use it."),
    Code.MARKETPLACE_NAME_TAKEN: _("A marketplace named %(name)s is already added, from %(source)s."),
    Code.MARKETPLACE_RENAMED: _("It now calls itself %(name)s."),
    Code.MARKETPLACE_INTERRUPTED: _("DAIV couldn’t finish the fetch. Add the marketplace again."),
    Code.DOCUMENT_SIZE: _("it’s larger than %(size)s"),
    Code.LISTING_LENGTH: _("it lists more than %(max)s plugins"),
    Code.ENTRY_COMMAND: _("it comes from running a command, which DAIV doesn’t do."),
    Code.ENTRY_NPM: _("it’s an npm package, which DAIV doesn’t install."),
    Code.ENTRY_ARCHIVE_HEADERS: _("its archive needs credentials, which DAIV doesn’t send."),
    Code.ENTRY_ARCHIVE_DIGEST: _("its archive has no SHA-256."),
    Code.ENTRY_INVALID: _("its entry isn’t valid: %(problem)s."),
    Code.ENTRY_NAME_TAKEN: _("another plugin in this marketplace has the same name."),
    Code.ENTRY_ESCAPES: _("its path leads outside the marketplace’s repository."),
    Code.INSTALL_NOT_ADMIN: _("Only admins can install plugins from marketplaces."),
    Code.ENTRY_NOT_FOUND: _("Not found. DAIV can’t read %(source)s, where this plugin lives."),
    Code.CONFLICTING_MANIFESTS: _(
        "Its plugin.json and its marketplace entry both list parts, and the entry doesn’t allow that."
    ),
    Code.ENTRY_GONE: _("%(marketplace)s no longer lists %(plugin)s."),
    Code.MARKETPLACE_GONE: _("The marketplace %(name)s was removed."),
    Code.ENTRY_PATH: _("Its marketplace entry names this path, which is missing or of the wrong kind"),
}

# These end the sentence that an entry's row starts.
_ENTRY_REASONS = frozenset({
    Code.ENTRY_COMMAND,
    Code.ENTRY_NPM,
    Code.ENTRY_ARCHIVE_HEADERS,
    Code.ENTRY_ARCHIVE_DIGEST,
    Code.ENTRY_INVALID,
    Code.ENTRY_NAME_TAKEN,
    Code.ENTRY_ESCAPES,
})

_FAILURES = {
    Code.NOT_FOUND: _("not found"),
    Code.PLATFORM_ACCESS: _("DAIV couldn’t fetch with its access to %(host)s"),
    Code.TOO_LARGE: _("too large"),
    Code.TIME_LIMIT: _("the fetch took too long"),
    Code.UNSAFE_FILES: _("unsafe files"),
    Code.INVALID_MANIFEST: _("invalid manifest, %(problem)s"),
    Code.INTERRUPTED: _("DAIV couldn’t finish the check"),
    Code.DIGEST_MISMATCH: _("the archive’s SHA-256 doesn’t match the one its entry gives"),
    Code.UNSUPPORTED_SOURCE: _("the archive isn’t a tar or zip DAIV can read"),
    Code.CONFLICTING_MANIFESTS: _("its plugin.json and its marketplace entry both list parts"),
    Code.ENTRY_ESCAPES: _("its path leads outside the marketplace’s repository"),
    Code.MARKETPLACE_TOO_LARGE: _("too large"),
    Code.NO_MARKETPLACE: _("it has no marketplace.json"),
    Code.INVALID_MARKETPLACE: _("its marketplace.json isn’t valid, %(problem)s"),
    Code.MARKETPLACE_RENAMED: _("it now calls itself %(name)s"),
}


@dataclass(frozen=True)
class Reason:
    """Why DAIV refused a plugin or a marketplace, or skips a part of one: a code and its parameters, which a worker
    writes and a page turns into text in its reader's language."""

    code: Code
    params: Mapping[str, Any] = field(default_factory=dict)

    @classmethod
    def of(cls, code: Code, **params: Any) -> Reason:
        return cls(code, params)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> Reason:
        return cls(Code(data["code"]), data.get("params", {}))

    def as_dict(self) -> dict[str, Any]:
        return {"code": self.code.value, "params": dict(self.params)}

    @property
    def failure(self) -> str:
        """The reason as the end of a sentence about a refresh that failed."""
        return self._fill(_FAILURES.get(self.code, _FAILURES[Code.INTERRUPTED]))

    def __str__(self) -> str:
        return self._fill(_TEXTS[self.code])

    @property
    def refusal(self) -> str:
        """The reason as a marketplace's page gives it for an install that it started."""
        if self.code == Code.REVIEW_EXPIRED:
            return gettext("This review expired. Select Review again.")
        return capfirst(str(self)) if self.code in _ENTRY_REASONS else str(self)

    def _fill(self, text: Any) -> str:
        params = self.params
        match self.code:
            case Code.TOO_LARGE | Code.MARKETPLACE_TOO_LARGE:
                params = {
                    "size": filesizeformat(params["size"]),
                    "files": number_format(params["files"], force_grouping=True),
                }
            case Code.FRONTMATTER_SIZE | Code.DOCUMENT_SIZE:
                params = {"size": filesizeformat(params["size"])}
            case Code.LISTING_LENGTH:
                params = {"max": number_format(params["max"], force_grouping=True)}
            case Code.INVALID_MANIFEST | Code.INVALID_MARKETPLACE | Code.ENTRY_INVALID:
                params = {"problem": str(Reason.from_dict(params["problem"]))}
        return text % params


class PluginRefusedError(Exception):
    """DAIV refuses to fetch or store a plugin or a marketplace, for a reason who asked for it can read."""

    def __init__(self, code: Code, **params: Any) -> None:
        self.reason = Reason.of(code, **params)
        super().__init__(code.value)

    @classmethod
    def too_large(cls) -> PluginRefusedError:
        return cls(Code.TOO_LARGE, size=settings.MAX_BYTES, files=settings.MAX_FILES)

    @classmethod
    def invalid_manifest(cls, code: Code, **params: Any) -> PluginRefusedError:
        return cls(Code.INVALID_MANIFEST, problem=Reason.of(code, **params).as_dict())

    @classmethod
    def invalid_marketplace(cls, code: Code, **params: Any) -> PluginRefusedError:
        return cls(Code.INVALID_MARKETPLACE, problem=Reason.of(code, **params).as_dict())


class PartSkippedError(Exception):
    """DAIV skips one of a plugin's parts, for a reason its installer can read."""

    def __init__(self, code: Code, **params: Any) -> None:
        self.reason = Reason.of(code, **params)
        super().__init__(code.value)
