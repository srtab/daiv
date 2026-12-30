"""Where a plugin or a marketplace comes from, and the fetch of one from a git repository without running anything the
repository or the worker names; ``archives`` fetches the https archives.

Git runs in an empty bare repository, with no config, hook or credential of the worker's. It connects only to the
address ``PublicResolver`` vetted, or to the connected git platform, whose access ``platform`` decides. A fetch has two
phases: the commit and its trees, then the files it needs, once they are counted: a plugin folder's, whose kinds are
checked too, or a marketplace's one ``marketplace.json``. Files are read from git's objects, never from a checkout.
"""

from __future__ import annotations

import ipaddress
import logging
import os
import posixpath
import re
import selectors
import shutil
import signal
import subprocess  # noqa: S404
import tempfile
import time
from abc import ABC, abstractmethod
from contextlib import suppress
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any, ClassVar, Self
from urllib.parse import quote, urlsplit

from git import GitCommandError

from codebase.clients.base import GIT_INHERITED_ENV, GIT_NO_PROMPT_ENV
from codebase.clients.checkout import scrub_userinfo
from core import worker_shutdown
from core.ssrf import BlockedAddressError, PublicResolver
from plugins.conf import settings
from plugins.platform import RecordedRepository
from plugins.reasons import Code, PluginRefusedError

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Mapping

    from codebase.clients.addresses import PlatformAddresses
    from codebase.clients.base import GitAuthEnv
    from plugins.platform import PlatformAccess

logger = logging.getLogger("daiv.plugins")

_URL_SCHEME = re.compile(r"^[a-z][a-z0-9+.-]*://[^\s]+", re.IGNORECASE)
_SCP_URL = re.compile(r"^[^\s@:/]+@[^\s@:/]+:[^\s]+")
_HOST = re.compile(r"[a-z0-9_]([a-z0-9_-]*[a-z0-9_])?(\.[a-z0-9_]([a-z0-9_-]*[a-z0-9_])?)*")
_NUMERIC_LABEL = re.compile(r"(0x[0-9a-f]*|[0-9]+)")
_CONTROL = re.compile(r"[\x00-\x20\x7f]")
# What ``git check-ref-format`` refuses in a ref, plus the refspec characters ``+`` (leading) and ``:``.
_REF_REFUSED = re.compile(r"[\x00-\x20\x7f~^:?*\[\\]|\.\.|@\{|//|^[+/]|[/.]$|\.lock$")
_SHA256 = re.compile(r"[0-9a-f]{64}")
_ARCHIVE_SUFFIX = re.compile(r"\.(tar(\.[a-z0-9]+)?|tgz|tbz2?|txz|tzst|zip)$", re.IGNORECASE)


@dataclass(frozen=True)
class PluginSource:
    """Where a plugin lives, at an HTTP(S) URL without credentials."""

    url: str

    DEFAULT_PORTS: ClassVar[dict[str, int]] = {"http": 80, "https": 443}

    @staticmethod
    def from_dict(data: Mapping[str, str]) -> GitSource | ArchiveSource:
        """The source whose :meth:`as_dict` gave ``data``."""
        return ArchiveSource(**data) if "sha256" in data else GitSource(**data)

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)

    def as_record(self) -> dict[str, Any]:
        """What a plugin's row keeps of the source."""
        return {**self.as_dict(), "url": self.bare_url}

    @property
    def bare_url(self) -> str:
        """The URL without its query, which holds a credential when an archive's is signed."""
        return self.url.partition("?")[0]

    @property
    def host(self) -> str:
        return (urlsplit(self.url).hostname or "").strip("[]")

    @property
    def port(self) -> int:
        parts = urlsplit(self.url)
        return parts.port or self.DEFAULT_PORTS.get(parts.scheme, 443)

    @classmethod
    def _rebuild(cls, text: str) -> str:
        """The HTTP(S) URL ``text`` holds, rebuilt from checked ASCII parts without its user info, query and fragment.

        Raises :class:`PluginRefusedError` for one DAIV must not hand to git or an HTTP client.
        """
        try:
            parts = urlsplit(text)
            port = parts.port
        except ValueError:
            raise PluginRefusedError(Code.UNSUPPORTED_SOURCE) from None
        if parts.scheme not in cls.DEFAULT_PORTS or not parts.hostname or _CONTROL.search(text):
            raise PluginRefusedError(Code.UNSUPPORTED_SOURCE)
        host = cls._ascii_host(parts.hostname)
        netloc = host if port in (None, cls.DEFAULT_PORTS[parts.scheme]) else f"{host}:{port}"
        path = quote(parts.path, safe="/%:@!$&'()*+,;=~")
        return f"{parts.scheme}://{netloc}{path}"

    @staticmethod
    def _ascii_host(host: str) -> str:
        if ":" in host:
            try:
                return f"[{ipaddress.IPv6Address(host)}]"
            except ValueError:
                raise PluginRefusedError(Code.UNSUPPORTED_SOURCE) from None
        # A trailing dot would make curl miss the pinned address, which is keyed by host name.
        host = host.rstrip(".").lower()
        with suppress(UnicodeError):
            host = host.encode("idna").decode("ascii").lower()
        if not _HOST.fullmatch(host):
            raise PluginRefusedError(Code.UNSUPPORTED_SOURCE)
        if _NUMERIC_LABEL.fullmatch(host.rpartition(".")[2]):
            # curl and the resolver may read short, octal or hexadecimal IPv4 forms differently.
            try:
                ipaddress.IPv4Address(host)
            except ValueError:
                raise PluginRefusedError(Code.UNSUPPORTED_SOURCE) from None
        return host


@dataclass(frozen=True)
class GitSource(PluginSource):
    """A git repository, at a ref (empty for the default branch) and a subdirectory (empty for the repository's root).
    Its URL is https, or the connected platform's own scheme."""

    ref: str = ""
    subdirectory: str = ""

    COMMIT: ClassVar[re.Pattern[str]] = re.compile(r"[0-9a-f]{40}")

    @staticmethod
    def is_url(text: str) -> bool:
        return bool(_URL_SCHEME.fullmatch(text) or _SCP_URL.fullmatch(text))

    @staticmethod
    def github_url(slug: str) -> str:
        """The clone URL that ``owner/repo`` is short for."""
        return f"https://github.com/{slug.removesuffix('.git')}.git"

    @classmethod
    def parse(
        cls, url: str, ref: str = "", subdirectory: str = "", *, platform: PlatformAddresses | None = None
    ) -> Self:
        """The source a person typed. An ssh or scp-style URL on ``platform`` becomes the repository's HTTP(S) one.

        Raises :class:`PluginRefusedError` for a source DAIV must not hand to git.
        """
        return cls(
            url=cls._parse_url(url.strip(), platform),
            ref=cls._parse_ref(ref.strip()),
            subdirectory=cls._parse_subdirectory(subdirectory.strip()),
        )

    @classmethod
    def _parse_url(cls, text: str, platform: PlatformAddresses | None) -> str:
        try:
            parts = urlsplit(text)
        except ValueError:
            raise PluginRefusedError(Code.UNSUPPORTED_SOURCE) from None
        over_http = parts.scheme in cls.DEFAULT_PORTS
        url = cls._rebuild(text).rstrip("/") if over_http else text
        repo_id = platform.repo_id(url) if platform else None
        if repo_id is None and parts.scheme != "https":
            raise PluginRefusedError(Code.UNSUPPORTED_SOURCE)
        if "@" in parts.netloc if over_http else parts.password is not None:
            if platform is None or repo_id is None:
                raise PluginRefusedError(Code.URL_CREDENTIALS)
            raise PluginRefusedError(Code.PLATFORM_URL_CREDENTIALS, host=platform.web.netloc)
        if parts.query or parts.fragment:
            raise PluginRefusedError(Code.UNSUPPORTED_SOURCE)
        if platform is None or repo_id is None or over_http:
            return url
        return cls._rebuild(platform.web.url(repo_id))

    @classmethod
    def _parse_ref(cls, ref: str) -> str:
        if ref.startswith("-"):
            raise PluginRefusedError(Code.UNSUPPORTED_SOURCE)
        if _REF_REFUSED.search(ref):
            raise PluginRefusedError(Code.NOT_FOUND)
        return ref.lower() if cls.COMMIT.fullmatch(ref.lower()) else ref

    @staticmethod
    def _parse_subdirectory(path: str) -> str:
        parts = [part for part in path.split("/") if part not in ("", ".")]
        if ".." in parts or any(char < " " or char == "\x7f" for char in path):
            raise PluginRefusedError(Code.UNSUPPORTED_SOURCE)
        return "/".join(parts)

    @property
    def repository(self) -> str:
        """The host and path, as pages and logs name the source: ``github.com/owner/repo``."""
        return self.url.partition("://")[2].removesuffix(".git")

    @property
    def label(self) -> str:
        return f"{self.repository}/{self.subdirectory}" if self.subdirectory else self.repository

    @property
    def folder_name(self) -> str:
        """The plugin folder's name: the subdirectory's, or else the repository's."""
        return posixpath.basename(self.label)

    @property
    def dot_git_url(self) -> str:
        """The URL with ``.git`` added; empty when it ends in it already, or has no path, where it would name another
        host."""
        path = urlsplit(self.url).path
        return f"{self.url}.git" if path and not path.endswith(".git") else ""

    @property
    def is_pinned(self) -> bool:
        """Whether it always gives the same files, so there is no update to look for."""
        return bool(self.COMMIT.fullmatch(self.ref))

    def at(self, commit: str) -> GitSource:
        return replace(self, ref=commit)


@dataclass(frozen=True)
class ArchiveSource(PluginSource):
    """An https archive that must have the SHA-256 ``sha256``."""

    sha256: str
    subdirectory: ClassVar[str] = ""

    @staticmethod
    def is_url(text: str) -> bool:
        return bool(_URL_SCHEME.fullmatch(text)) and text.lower().startswith("https://")

    @staticmethod
    def is_archive(path: str) -> bool:
        return bool(_ARCHIVE_SUFFIX.search(path))

    @staticmethod
    def is_sha256(text: str) -> bool:
        return bool(_SHA256.fullmatch(text.lower()))

    @classmethod
    def parse(cls, url: str, sha256: str) -> Self:
        """The archive a person typed. Its URL keeps its query, which some servers need to name the file.

        Raises :class:`PluginRefusedError` for a source DAIV must not fetch.
        """
        text = url.strip()
        rebuilt = cls._rebuild(text)
        if not cls.is_url(text) or not cls.is_sha256(sha256):
            raise PluginRefusedError(Code.UNSUPPORTED_SOURCE)
        parts = urlsplit(text)
        if "@" in parts.netloc:
            raise PluginRefusedError(Code.URL_CREDENTIALS)
        query = quote(parts.query, safe="/?%:@!$&'()*+,;=~")
        return cls(url=f"{rebuilt}?{query}" if query else rebuilt, sha256=sha256.lower())

    @property
    def label(self) -> str:
        """The host and path."""
        return self.bare_url.removeprefix("https://")

    @property
    def folder_name(self) -> str:
        """The plugin's name when the archive has no single folder at its root to name it."""
        return _ARCHIVE_SUFFIX.sub("", posixpath.basename(self.label)) or self.host

    @property
    def is_pinned(self) -> bool:
        return True

    def at(self, commit: str) -> ArchiveSource:
        """The archive whose SHA-256 is ``commit``."""
        return replace(self, sha256=commit)


@dataclass(frozen=True)
class PluginFile:
    content: bytes
    executable: bool = False


@dataclass(frozen=True)
class FetchedPlugin:
    commit: str
    """The commit, or an archive's SHA-256."""
    files: Mapping[str, PluginFile]
    """The plugin folder's files, by their path under it."""
    folder_name: str
    repository: RecordedRepository | None = None
    """The platform repository DAIV used its own access for; ``None`` for a fetch without credentials."""


@dataclass(frozen=True)
class FetchedMarketplace:
    commit: str
    document: bytes
    """Its ``marketplace.json``."""
    repository: RecordedRepository | None = None
    """The platform repository DAIV used its own access for; ``None`` for a fetch without credentials."""


@dataclass(frozen=True)
class FetchLimits:
    """The most one fetch may bring: ``code`` refuses what holds more."""

    max_bytes: int
    max_files: int
    code: Code

    @property
    def exceeded(self) -> PluginRefusedError:
        return PluginRefusedError(self.code, size=self.max_bytes, files=self.max_files)


@dataclass(frozen=True)
class TreeEntry:
    """A file or link of a :class:`FileTree`; ``oid`` names its content, by git's object id or the tree's own."""

    oid: str
    executable: bool = False
    link: bool = False


class FileTree:
    """The plugin folder's files and links by path, and what each link leads to."""

    MAX_HOPS = 40
    MAX_LINK_BYTES = 4096

    def __init__(self) -> None:
        self.entries: dict[str, TreeEntry] = {}
        self._children: dict[str, set[str]] = {"": set()}

    @classmethod
    def of_listing(cls, listing: bytes) -> Self:
        """The tree ``git ls-tree -r -z`` lists."""
        tree = cls()
        for record in listing.split(b"\0"):
            if record:
                tree._add_record(record)
        return tree

    def _add_record(self, record: bytes) -> None:
        meta, _, raw_path = record.partition(b"\t")
        mode, _, oid = meta.decode("ascii").split(" ")
        try:
            path = raw_path.decode("utf-8")
        except UnicodeDecodeError:
            raise PluginRefusedError(Code.UNSAFE_FILES) from None
        if mode == "120000":
            self.add(path, TreeEntry(oid, link=True))
        elif mode.startswith("100"):
            self.add(path, TreeEntry(oid, executable=bool(int(mode, 8) & 0o100)))
        else:
            raise PluginRefusedError(Code.UNSAFE_FILES)

    def add(self, path: str, entry: TreeEntry) -> None:
        """Raises :class:`PluginRefusedError` for a path git would not check out, or one the tree already holds."""
        parts = path.split("/")
        if any(part in ("", ".", "..") or part.lower() == ".git" for part in parts) or path in self.entries:
            raise PluginRefusedError(Code.UNSAFE_FILES)
        parent = ""
        for part in parts[:-1]:
            child = posixpath.join(parent, part)
            if child in self.entries:
                raise PluginRefusedError(Code.UNSAFE_FILES)
            self._children[parent].add(part)
            self._children.setdefault(child, set())
            parent = child
        if path in self._children:
            raise PluginRefusedError(Code.UNSAFE_FILES)
        self._children[parent].add(parts[-1])
        self.entries[path] = entry

    def resolve(self, targets: Mapping[str, bytes], sizes: Mapping[str, int]) -> dict[str, TreeEntry]:
        """Every file by path, with each link replaced by what it leads to. ``targets`` holds the links' text and
        ``sizes`` the files' bytes, both by object id; the plugin's caps count every copy a link makes."""
        files: dict[str, TreeEntry] = {}
        total = 0
        pending: list[tuple[str, str, frozenset[str]]] = [("", "", frozenset())]
        while pending:
            path, real, inside = pending.pop()
            if real in self._children:
                if real in inside:
                    raise PluginRefusedError(Code.UNSAFE_FILES)
                for name in self._children[real]:
                    child = posixpath.join(real, name)
                    if child in self.entries and self.entries[child].link:
                        child = self._follow(child, targets)
                    pending.append((posixpath.join(path, name), child, inside | {real}))
            else:
                files[path] = self.entries[real]
                total += sizes[files[path].oid]
            if len(files) > settings.MAX_FILES or total > settings.MAX_BYTES:
                raise PluginRefusedError.too_large()
        return files

    def _follow(self, link: str, targets: Mapping[str, bytes]) -> str:
        """The file or directory ``link`` leads to, through any link on the way."""
        hops = 0
        *real, name = link.split("/")
        pending = [name]
        while pending:
            part = pending.pop()
            if part in ("", "."):
                continue
            if part == "..":
                if not real:
                    raise PluginRefusedError(Code.UNSAFE_FILES)
                real.pop()
                continue
            path = "/".join([*real, part])
            entry = self.entries.get(path)
            if entry is not None and entry.link:
                hops += 1
                try:
                    target = targets[entry.oid].decode("utf-8")
                except UnicodeDecodeError:
                    raise PluginRefusedError(Code.UNSAFE_FILES) from None
                if hops > self.MAX_HOPS or target.startswith("/"):
                    raise PluginRefusedError(Code.UNSAFE_FILES)
                pending += target.split("/")[::-1]
            elif path in self._children or (entry is not None and not pending):
                real.append(part)
            else:
                raise PluginRefusedError(Code.UNSAFE_FILES)
        return "/".join(real)


class _GitError(GitCommandError):
    """A git command failed; the message is the end of what it printed. It is the error the platform client knows a
    refused token by."""

    def __init__(self, message: str) -> None:
        super().__init__(["git"], 128, stderr=message)
        self._message = message

    def __str__(self) -> str:
        return self._message


@dataclass(frozen=True)
class _Remote:
    """What git fetches from.

    Args:
        url: The repository's clone URL.
        addresses: The host's vetted addresses, the only ones git connects to; ``None`` for the connected platform.
        auth: The credential for the platform, handed to git through its environment.
        dot_git_url: Where to go on when ``url`` answers with a redirect, if anywhere.
    """

    url: str
    addresses: tuple[str, ...] | None = None
    auth: GitAuthEnv | None = None
    dot_git_url: str = ""

    NAME: ClassVar[str] = "source"

    @property
    def config(self) -> list[str]:
        config = [
            f"remote.{self.NAME}.url={self.url}",
            f"remote.{self.NAME}.promisor=true",
            f"remote.{self.NAME}.partialclonefilter=blob:none",
        ]
        source = PluginSource(self.url)
        if self.addresses is not None and self.addresses != (source.host,):
            pinned = ",".join(f"[{address}]" if ":" in address else address for address in self.addresses)
            config.append(f"http.curloptResolve={source.host}:{source.port}:{pinned}")
        return config

    @property
    def env(self) -> dict[str, str]:
        auth = self.auth.as_env() if self.auth else {}
        return {**auth, "GIT_ALLOW_PROTOCOL": "https" if self.addresses is not None else urlsplit(self.url).scheme}

    def scrub(self, text: str) -> str:
        """What git printed, without any credential."""
        return scrub_userinfo(self.auth.scrub(text) if self.auth else text)


class FetchWatch:
    """What ends a fetch early: its deadline, which runs from here, the person's cancel or the worker's shutdown."""

    CANCEL_POLL_SECONDS = 0.5

    def __init__(self, cancelled: Callable[[], bool]) -> None:
        self._deadline = time.monotonic() + settings.FETCH_TIMEOUT_SECONDS
        self._cancelled = cancelled
        self._next_cancel_check = 0.0

    def check(self) -> None:
        now = time.monotonic()
        if worker_shutdown.requested():
            raise PluginRefusedError(Code.INTERRUPTED)
        if now > self._deadline:
            raise PluginRefusedError(Code.TIME_LIMIT, seconds=settings.FETCH_TIMEOUT_SECONDS)
        if now >= self._next_cancel_check:
            if self._cancelled():
                raise PluginRefusedError(Code.CANCELLED)
            self._next_cancel_check = now + self.CANCEL_POLL_SECONDS


class SourceUnchangedError(Exception):
    """The source is still at the commit the caller knows, so none of its files were fetched."""


class SourceFetcher[S: PluginSource, F = FetchedPlugin](ABC):
    """Fetches one plugin or marketplace from its source. Its time runs from its creation.

    Args:
        source: What to fetch.
        cancelled: Whether the person cancelled the fetch, asked while it runs.
    """

    def __init__(self, source: S, *, cancelled: Callable[[], bool] = lambda: False) -> None:
        self.source = source
        self._watch = FetchWatch(cancelled)

    def check(self) -> None:
        """Raises :class:`PluginRefusedError` when the fetch must end, also while its files are read after ``fetch``."""
        self._watch.check()

    @abstractmethod
    def fetch(self) -> F:
        """The source's files, under what identifies their version.

        Raises :class:`PluginRefusedError` when the source is refused or the fetch is stopped.
        """


class _Git:
    """Git in one empty bare repository, watched: every process is killed with its helpers when ``watch`` ends the
    fetch or the work folder outgrows its bound.

    Args:
        work: The empty folder git works in.
        env: The only environment git gets.
        watch: What ends the fetch early.
        scrub: Takes the credentials out of what git prints when it fails.
        limits: What refuses the source when git outgrows a bound.
    """

    POLL_SECONDS = 0.1
    # A hostile pack can hold a small delta that expands to gigabytes in git's memory.
    MEMORY_LIMIT_KIB = 2 * 1024 * 1024
    MAX_OUTPUT_BYTES = 32 * 1024 * 1024
    CONFIG = (
        "core.hooksPath=/dev/null",
        "core.fsmonitor=false",
        "core.bigFileThreshold=1m",
        "credential.helper=",
        "fetch.fsckObjects=false",
        "fetch.negotiationAlgorithm=noop",
        "fetch.recurseSubmodules=false",
        "fetch.unpackLimit=1",
        "gc.auto=0",
        "http.followRedirects=false",
        "maintenance.auto=false",
        "pack.threads=1",
        "transfer.bundleURI=false",
    )

    def __init__(
        self, work: Path, env: Mapping[str, str], watch: FetchWatch, scrub: Callable[[str], str], limits: FetchLimits
    ) -> None:
        self.repository = work / "repository"
        self._stdin = work / "stdin"
        self._stderr = work / "stderr"
        self._work = work
        self._env = dict(env)
        self._fetch_watch = watch
        self._scrub = scrub
        self._limits = limits

    def run(
        self,
        *args: str,
        config: Iterable[str] = (),
        stdin: bytes = b"",
        max_bytes: int = MAX_OUTPUT_BYTES,
        max_records: int | None = None,
        max_folder: int | None = None,
    ) -> bytes:
        """What ``git args`` prints.

        Raises :class:`_GitError` when it fails, and :class:`PluginRefusedError` when the watch ends it.

        Args:
            config: ``key=value`` pairs for this command only.
            stdin: What the command reads.
            max_bytes: The most it may print.
            max_records: The most NUL-ended records it may print.
            max_folder: The most bytes the work folder may hold while it runs.
        """
        flags = [flag for pair in (*self.CONFIG, *config) for flag in ("-c", pair)]
        command = ["git", f"--git-dir={self.repository}", *flags, *args]
        self._stdin.write_bytes(stdin)
        with (
            self._stdin.open("rb") as source,
            self._stderr.open("wb") as errors,
            subprocess.Popen(  # noqa: S603
                ["/bin/sh", "-c", 'ulimit -v "$1" && shift && exec "$@"', "sh", str(self.MEMORY_LIMIT_KIB), *command],
                cwd=self._work,
                env=self._env,
                stdin=source,
                stdout=subprocess.PIPE,
                stderr=errors,
                start_new_session=True,
            ) as process,
        ):
            try:
                output = self._watch(process, max_bytes, max_records, max_folder)
            finally:
                # Also after a clean exit: a helper git left behind would outlive the work folder.
                with suppress(ProcessLookupError, PermissionError):
                    os.killpg(process.pid, signal.SIGKILL)
        if process.returncode != 0:
            # Scrubbed before it is cut, which could leave half a credential nothing recognizes.
            printed = self._scrub(self._stderr.read_bytes()[-65536:].decode(errors="replace"))
            message = " ".join(printed[-2000:].split())
            if process.returncode in (126, 127):
                raise RuntimeError(f"Could not run git: {message}")
            if "out of memory" in message.lower():
                raise self._limits.exceeded
            raise _GitError(message)
        return output

    def _watch(
        self, process: subprocess.Popen[bytes], max_bytes: int, max_records: int | None, max_folder: int | None
    ) -> bytes:
        output = bytearray()
        records = 0
        next_check = 0.0
        stdout = process.stdout
        assert stdout is not None
        with selectors.DefaultSelector() as selector:
            selector.register(stdout, selectors.EVENT_READ)
            while selector.get_map() or not self._exited(process):
                now = time.monotonic()
                if now >= next_check:
                    self._check(max_folder)
                    next_check = now + self.POLL_SECONDS
                if not selector.get_map():
                    time.sleep(0.01)
                    continue
                if not selector.select(self.POLL_SECONDS):
                    continue
                chunk = os.read(stdout.fileno(), 65536)
                if not chunk:
                    selector.unregister(stdout)
                    continue
                output += chunk
                records += chunk.count(b"\0")
                if len(output) > max_bytes or (max_records is not None and records > max_records):
                    raise self._limits.exceeded
        self._check(max_folder)
        return bytes(output)

    @staticmethod
    def _exited(process: subprocess.Popen[bytes]) -> bool:
        """Whether ``process`` ended, leaving it unreaped so its group id stays its own until the group is killed."""
        return os.waitid(os.P_PID, process.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT) is not None

    def _check(self, max_folder: int | None) -> None:
        self._fetch_watch.check()
        if max_folder is not None and self.folder_bytes() > max_folder:
            raise self._limits.exceeded

    def folder_bytes(self) -> int:
        total = 0
        for folder, _, names in self._work.walk():
            for name in names:
                with suppress(FileNotFoundError):
                    total += (folder / name).lstat().st_size
        return total


class GitFetcher[F: (FetchedPlugin, FetchedMarketplace)](SourceFetcher[GitSource, F]):
    """Fetches one plugin or marketplace from a git repository.

    Args:
        source: What to fetch.
        platform: The person's access to the connected platform; without it, every host is another host.
        cancelled: Whether the person cancelled the fetch, asked while it runs.
        known_commit: The commit the caller has already, whose files it doesn't need again.
    """

    # Trees, indexes and git's own files, on top of the source's.
    OVERHEAD_BYTES = 8 * 1024 * 1024
    REDIRECTED = re.compile(r"returned error: 30[1278]\b")

    def __init__(
        self,
        source: GitSource,
        *,
        platform: PlatformAccess | None = None,
        cancelled: Callable[[], bool] = lambda: False,
        known_commit: str = "",
    ) -> None:
        super().__init__(source, cancelled=cancelled)
        self._platform = platform
        self._known_commit = known_commit

    @property
    @abstractmethod
    def limits(self) -> FetchLimits: ...

    @property
    def unfiltered_bytes(self) -> int:
        """What a server that ignores the blob filter may send."""
        return self.limits.max_bytes

    @abstractmethod
    def _read(self, git: _Git, remote: _Remote, commit: str) -> F:
        """What the source holds at ``commit``, whose trees are fetched."""

    def fetch(self) -> F:
        """The source's commit and files. Leaves nothing on the worker's disk.

        Raises :class:`PluginRefusedError` when the source is refused or the fetch is stopped, and
        :class:`SourceUnchangedError` when it is at the known commit.
        """
        try:
            repo_id = self._platform.addresses.repo_id(self.source.url) if self._platform else None
            if self._platform is None or repo_id is None:
                addresses = tuple(self._vetted_addresses())
                return self._fetch_from(_Remote(self.source.url, addresses, dot_git_url=self.source.dot_git_url))
            return self._fetch_from_platform(self._platform, repo_id)
        except _GitError as err:
            logger.warning("Git could not fetch the plugin source %s: %s", self.source.label, err)
            raise PluginRefusedError(Code.NOT_FOUND) from None

    def _fetch_from_platform(self, platform: PlatformAccess, repo_id: str) -> F:
        repository = platform.repository(repo_id)
        if repository is None:
            return self._fetch_from(_Remote(platform.addresses.configured.url(repo_id)))
        clone_url = repository.clone_url
        fetched = platform.with_token(repository, lambda auth: self._fetch_from(_Remote(clone_url, auth=auth)))
        return replace(fetched, repository=RecordedRepository.of(repository))

    def _fetch_from(self, remote: _Remote) -> F:
        work = Path(tempfile.mkdtemp(prefix="daiv-plugin-"))
        try:
            git = _Git(work, self._env(work) | remote.env, self._watch, remote.scrub, self.limits)
            return self._fetch(git, remote)
        finally:
            shutil.rmtree(work, ignore_errors=True)

    def _vetted_addresses(self) -> list[str]:
        try:
            return PublicResolver.resolve(self.source.host, timeout=settings.FETCH_TIMEOUT_SECONDS)
        except BlockedAddressError as err:
            logger.warning("Refused to connect to the plugin source %s: %s", self.source.label, err)
            raise PluginRefusedError(Code.NOT_FOUND) from None

    def _env(self, work: Path) -> dict[str, str]:
        home = work / "home"
        home.mkdir()
        return {
            **{name: os.environ[name] for name in GIT_INHERITED_ENV if name in os.environ},  # noqa: TID251
            **GIT_NO_PROMPT_ENV,
            # After the inherited ones, which name the worker's own home and git config.
            "HOME": str(home),
            "LC_ALL": "C",
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_SYSTEM": os.devnull,
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_NO_LAZY_FETCH": "1",
        }

    def _fetch_commit(self, git: _Git, remote: _Remote) -> _Remote:
        """Fetches the source's commit and trees, and returns the remote that gave them.

        Raises :class:`SourceUnchangedError` when it is the known commit, asked for alone first: ``git ls-remote`` would
        list every ref of the repository, often more than its trees.
        """
        if not self._known_commit:
            return self._fetch_ref(git, remote, "blob:none")
        try:
            remote = self._fetch_ref(git, remote, "tree:0")
            self._new_commit(git)
            # Fails unless the server ignored the filter, and so sent everything.
            self._object_id(git, "FETCH_HEAD^{tree}")
        except _GitError:
            # Also a server that refuses that filter, which may take this one.
            return self._fetch_ref(git, remote, "blob:none")
        return remote

    def _new_commit(self, git: _Git) -> str:
        commit = self._object_id(git, "FETCH_HEAD^{commit}")
        if commit == self._known_commit:
            raise SourceUnchangedError(commit)
        return commit

    def _fetch_ref(self, git: _Git, remote: _Remote, omitted: str) -> _Remote:
        """Fetches what the source's ref leads to without the ``omitted`` objects, and returns the remote that gave it.

        GitLab redirects a repository's page URL to its ``.git`` one, which is tried here since git follows no redirect.
        """
        try:
            self._fetch_filtered(git, remote, omitted)
        except _GitError as err:
            if not remote.dot_git_url or not self.REDIRECTED.search(str(err)):
                raise
            remote = replace(remote, url=remote.dot_git_url, dot_git_url="")
            self._fetch_filtered(git, remote, omitted)
        return remote

    def _fetch_filtered(self, git: _Git, remote: _Remote, omitted: str) -> None:
        git.run(
            "fetch",
            "--quiet",
            "--depth=1",
            "--no-tags",
            f"--filter={omitted}",
            "--end-of-options",
            remote.NAME,
            self.source.ref or "HEAD",
            config=remote.config,
            max_folder=self.OVERHEAD_BYTES + self.unfiltered_bytes,
        )

    def _fetch(self, git: _Git, remote: _Remote) -> F:
        git.run("init", "--quiet", "--bare", "--template=")
        remote = self._fetch_commit(git, remote)
        return self._read(git, remote, self._new_commit(git))

    def _fetch_files(self, git: _Git, remote: _Remote, oids: list[str], *, max_folder: int) -> dict[str, int]:
        """Fetches the files ``oids`` name, while the repository stays under ``max_folder`` bytes, and returns their
        sizes."""
        if oids:
            git.run(
                "fetch",
                "--quiet",
                "--no-tags",
                "--no-write-fetch-head",
                "--filter=blob:none",
                "--stdin",
                remote.NAME,
                config=remote.config,
                stdin=self._lines(oids),
                max_folder=max_folder,
            )
        return self._sizes(git, oids)

    @staticmethod
    def _object_id(git: _Git, expression: str) -> str:
        return git.run("rev-parse", "--verify", "--quiet", "--end-of-options", expression).decode().strip()

    def _sizes(self, git: _Git, oids: list[str]) -> dict[str, int]:
        sizes = {}
        for line in git.run("cat-file", "--batch-check", stdin=self._lines(oids)).decode().splitlines():
            fields = line.split(" ")
            if len(fields) != 3 or fields[1] != "blob":
                raise _GitError(f"the server did not send {fields[0]}")
            sizes[fields[0]] = int(fields[2])
        return sizes

    def _contents(self, git: _Git, oids: list[str], sizes: Mapping[str, int]) -> dict[str, bytes]:
        if not oids:
            return {}
        expected = sum(sizes[oid] for oid in oids)
        output = git.run("cat-file", "--batch", stdin=self._lines(oids), max_bytes=expected + 200 * len(oids))
        contents = {}
        position = 0
        for oid in oids:
            start = output.index(b"\n", position) + 1
            position = start + sizes[oid] + 1
            contents[oid] = output[start : position - 1]
        return contents

    @staticmethod
    def _lines(oids: list[str]) -> bytes:
        return "".join(f"{oid}\n" for oid in oids).encode()


class PluginFetcher(GitFetcher[FetchedPlugin]):
    """Fetches the files of one plugin."""

    # For a plugin in a subdirectory, the server may send the rest of the repository too.
    UNFILTERED_BYTES = 100 * 1024 * 1024

    @property
    def limits(self) -> FetchLimits:
        return FetchLimits(settings.MAX_BYTES, settings.MAX_FILES, Code.TOO_LARGE)

    @property
    def unfiltered_bytes(self) -> int:
        return self.UNFILTERED_BYTES if self.source.subdirectory else super().unfiltered_bytes

    def _read(self, git: _Git, remote: _Remote, commit: str) -> FetchedPlugin:
        tree = FileTree.of_listing(self._listing(git, commit))
        oids = sorted({entry.oid for entry in tree.entries.values()})
        max_folder = git.folder_bytes() + self.limits.max_bytes + self.OVERHEAD_BYTES
        sizes = self._fetch_files(git, remote, oids, max_folder=max_folder)
        links = sorted({entry.oid for entry in tree.entries.values() if entry.link})
        if any(sizes[oid] > tree.MAX_LINK_BYTES for oid in links):
            raise PluginRefusedError(Code.UNSAFE_FILES)
        files = tree.resolve(self._contents(git, links, sizes), sizes)
        contents = self._contents(git, sorted({entry.oid for entry in files.values()}), sizes)
        return FetchedPlugin(
            commit=commit,
            files={path: PluginFile(contents[files[path].oid], files[path].executable) for path in sorted(files)},
            folder_name=self.source.folder_name,
        )

    def _listing(self, git: _Git, commit: str) -> bytes:
        root = f"{commit}^{{tree}}"
        if self.source.subdirectory:
            try:
                root = self._object_id(git, f"{commit}:{self.source.subdirectory}")
                kind = git.run("cat-file", "-t", root).decode().strip()
            except _GitError:
                kind = ""
            if kind != "tree":
                raise PluginRefusedError.invalid_manifest(Code.NO_PLUGIN_AT, path=self.source.subdirectory)
        return git.run("ls-tree", "-r", "-z", "--full-tree", root, max_records=self.limits.max_files)


class MarketplaceFetcher(GitFetcher[FetchedMarketplace]):
    """Fetches the ``marketplace.json`` of one marketplace, and none of its repository's other files."""

    PATH = b".claude-plugin/marketplace.json"
    # The marketplace's page reads the document on every view.
    MAX_DOCUMENT_BYTES = 5 * 1024 * 1024

    @property
    def limits(self) -> FetchLimits:
        return FetchLimits(settings.MARKETPLACE_MAX_BYTES, settings.MARKETPLACE_MAX_FILES, Code.MARKETPLACE_TOO_LARGE)

    def _read(self, git: _Git, remote: _Remote, commit: str) -> FetchedMarketplace:
        listing = git.run("ls-tree", "-r", "-z", "--full-tree", f"{commit}^{{tree}}", max_records=self.limits.max_files)
        oid = self._document_oid(listing)
        sizes = self._fetch_files(git, remote, [oid], max_folder=self.limits.max_bytes + self.OVERHEAD_BYTES)
        if sizes[oid] > self.MAX_DOCUMENT_BYTES:
            raise PluginRefusedError.invalid_marketplace(Code.DOCUMENT_SIZE, size=self.MAX_DOCUMENT_BYTES)
        return FetchedMarketplace(commit, self._contents(git, [oid], sizes)[oid])

    def _document_oid(self, listing: bytes) -> str:
        for record in listing.split(b"\0"):
            meta, _, path = record.partition(b"\t")
            if path == self.PATH and meta.startswith(b"100"):
                return meta.decode("ascii").split(" ")[2]
        raise PluginRefusedError(Code.NO_MARKETPLACE)
