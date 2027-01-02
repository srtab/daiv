import asyncio
import functools
import gc
import io
import json
import os
import re
import socket
import subprocess  # noqa: S404
import tarfile
import threading
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from gettext import NullTranslations
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, Literal
from unittest.mock import AsyncMock, Mock, patch

from django.conf import settings
from django.core import mail
from django.core.cache import cache
from django.db import NotSupportedError, connections
from django.db.models.sql.compiler import SQLCompiler
from django.db.models.sql.constants import LOUTER
from django.test import Client
from django.urls import reverse
from django.utils.translation.trans_real import DjangoTranslation

import httpx
import pytest
from allauth.mfa.models import Authenticator
from bs4 import BeautifulSoup
from dashboard.landing import PROJECT_HOST
from deepagents.backends.composite import CompositeBackend
from deepagents.backends.protocol import BackendProtocol
from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage, ToolMessage
from pydantic import HttpUrl, SecretStr
from sandbox_envs.spec import SandboxSpec
from skills.bundle import SkillBundle
from skills.catalog import FolderSkills, SkillCatalog, SkillOrigin
from webhooks.conf import settings as webhooks_settings

from accounts.models import Role
from accounts.models import User as AccountUser
from automation.agent import provider_health
from automation.agent.agent_settings import AgentSettings, RunOverrides, resolve_agent_settings
from automation.agent.artifacts import ArtifactError, ArtifactFile
from automation.agent.constants import REPO_PATH
from automation.agent.workspace.sandbox_backend import SandboxFileBackend
from automation.agent.workspace.session import SandboxSession
from codebase.base import GitPlatform, MergeRequest, Repository, User
from codebase.clients import RepoClient
from codebase.conf import settings as codebase_settings
from codebase.repo_config import RepositoryConfig
from core.conf import settings as core_settings
from core.models import (
    PROVIDERS_CACHE_KEY,
    SITE_CONFIGURATION_CACHE_KEY,
    WEB_FETCH_AUTH_HEADERS_CACHE_KEY,
    LoadStatus,
    Provider,
    ProviderType,
    WebFetchAuthHeader,
)
from core.sandbox.capabilities import CAPABILITIES_CACHE_KEY, UNREACHABLE
from core.sandbox.schemas import (
    BrowserStartRequest,
    BrowserStartResponse,
    BrowserStopResponse,
    EgressConfigRequest,
    FsWriteRequest,
    FsWriteResponse,
    RunCommandResult,
    RunCommandsRequest,
    RunCommandsResponse,
    SandboxCapabilities,
    SandboxNodeStatus,
    SandboxVersion,
    StartSessionRequest,
)
from core.site_settings import SiteSnapshot, site_settings
from core.ssrf import parse_network
from tests.unit_tests.fake_network import FakeDNS, FakeNetwork
from tests.unit_tests.migrated_database import MigratedDatabase
from tests.unit_tests.page_crawl import FIRST_PK, LONG, PageObjects

if TYPE_CHECKING:
    from collections.abc import Callable, Generator


SPENT_MODEL = "claude-haiku-4-5"


def _spending_model() -> GenericFakeChatModel:
    message = AIMessage(
        content="",
        usage_metadata={"input_tokens": 50, "output_tokens": 5, "total_tokens": 55},
        response_metadata={"model_name": SPENT_MODEL},
    )
    return GenericFakeChatModel(
        messages=iter([message]), metadata={"daiv_provider_slug": "anthropic", "daiv_provider_name": "Anthropic"}
    )


def spending(result: Any):
    """A sync stand-in for a model-backed call: one stubbed model call that reports usage, then ``result``."""

    def _call(*_args, **_kwargs):
        _spending_model().invoke("x")
        return result

    return _call


def aspending(result: Any):
    """:func:`spending` for an ``ainvoke``."""

    async def _call(*_args, **_kwargs):
        await _spending_model().ainvoke("x")
        return result

    return _call


def site_snapshot(**overrides: Any) -> SiteSnapshot:
    """The site at its field defaults with ``overrides`` on top, for code that takes a ``SiteSnapshot``."""
    return SiteSnapshot(**site_settings.FIELD_DEFAULTS | overrides)


@contextmanager
def no_site_model(**repo_models: str) -> Generator[Mock]:
    """A site with no default agent model, where each repository's ``.daiv.yml`` sets what ``repo_models`` gives it
    (``{"a/b": model}``). Yields the mock that reads those files."""

    def read(repo_id: str, **_: Any) -> RepositoryConfig:
        return RepositoryConfig(models={"agent": {"model": repo_models.get(repo_id)}})

    with (
        patch.multiple(site_settings, agent_model_name=""),
        patch.object(RepositoryConfig, "get_config", side_effect=read) as get_config,
    ):
        yield get_config


def agent_settings(
    *, site: SiteSnapshot | None = None, repo: RepositoryConfig | None = None, run: RunOverrides | None = None
) -> AgentSettings:
    """What ``resolve_agent_settings`` gives ``run`` on ``site`` for ``repo``: by default, no overrides on the field
    defaults for a ``.daiv.yml`` that sets nothing."""
    return resolve_agent_settings(
        site=site or site_snapshot(), repo=repo or RepositoryConfig(), run=run or RunOverrides()
    )


def sandbox_spec(
    *,
    base_image: str | None = "python:3.12",
    egress: EgressConfigRequest | None = None,
    package_registries: bool = False,
    browser: bool = False,
    docker: bool = False,
    name: str = "",
) -> SandboxSpec:
    return SandboxSpec(
        base_image=base_image,
        memory_bytes=None,
        cpus=None,
        env_vars={},
        egress=egress,
        package_registries=package_registries,
        browser=browser,
        docker=docker,
        name=name,
    )


@contextmanager
def stub_sandbox_spec(spec: SandboxSpec | None = None):
    """Stub ``build_sandbox_spec`` so a run needs no environment rows; the mock records the env id each run
    asked for."""
    built = spec or sandbox_spec(base_image=None)
    with patch("sandbox_envs.services.build_sandbox_spec", new=AsyncMock(return_value=built)) as build:
        yield build


def acquired_session(
    client,
    session_id: str = "sess-1",
    *,
    spec: SandboxSpec | None = None,
    egress: EgressConfigRequest | None = None,
    credential_source=None,
) -> SandboxSession:
    """A ``SandboxSession`` holding ``session_id`` as ``acquire`` leaves it, started with ``egress`` and recorded in the
    checkpoint, for tests of what runs on an already-acquired session."""
    session = SandboxSession(client, spec or sandbox_spec(), credential_source=credential_source)
    session._session_id, session._egress = session_id, egress
    session.mark_checkpointed()
    return session


def sandbox_backend_on(client, session_id: str = "sess-1") -> SandboxFileBackend:
    """A ``SandboxFileBackend`` over an acquired session on ``client``."""
    return SandboxFileBackend(acquired_session(client, session_id))


def unacquired_backend(client=None) -> SandboxFileBackend:
    """A ``SandboxFileBackend`` whose session nothing has acquired, as a slash-command turn leaves it."""
    return SandboxFileBackend(SandboxSession(client or FakeSandboxClient(), sandbox_spec()))


def json_ld(content: str | bytes) -> dict[str, dict]:
    """A page's JSON-LD blocks, keyed by their top-level ``@type``."""
    scripts = BeautifulSoup(content, "html.parser").find_all("script", type="application/ld+json")
    blocks = [json.loads(script.string) for script in scripts]
    by_type = {block["@type"]: block for block in blocks}
    assert len(by_type) == len(blocks), "two JSON-LD blocks share a @type"
    return by_type


def view_tabs(response, label: str) -> list[tuple[str, str, bool]]:
    """The links of the page's ``label`` tabs: text, address, and whether each is the open view."""
    links = BeautifulSoup(response.content, "html.parser").select(f'main nav[aria-label="{label}"] a')
    return [(link.get_text(strip=True), link["href"], link.has_attr("aria-current")) for link in links]


def recording_backend(*, error: str | None = None) -> CompositeBackend:
    """A backend rooted at ``/workspace`` whose ``awrite`` records its calls and reports ``error``, writing nothing."""
    backend = CompositeBackend(default=unacquired_backend(), routes={}, artifacts_root="/workspace")
    backend.awrite = AsyncMock(return_value=Mock(error=error))
    return backend


@dataclass
class FakeSandboxSession:
    request: StartSessionRequest
    state: Literal["running", "stopped"] = "running"
    egress: EgressConfigRequest | None = None
    repo_files: frozenset[str] | None = None
    skills: dict[str, bytes] = field(default_factory=dict)
    skill_parts: dict[str, bytes] = field(default_factory=dict)
    repos_files: frozenset[str] | None = None


class FakeSandboxClient:
    """In-memory ``DAIVSandboxClient``: sessions, seeded files, a call log and failure switches.

    Like the real client, it starts closed (``opened()`` builds one as ``set_runtime_ctx`` hands it
    to the run), a call on a closed client raises ``AttributeError`` without reaching the log, and
    ``session_exists`` returns ``False`` on a 404. Like the real sandbox, commands 404 on a missing
    session and restart a stopped one, ``fail_fast`` stops at the first non-zero exit,
    ``close_session`` is idempotent, ``update_egress`` 409s on a session started without egress, and
    ``start_session`` 400s on a request for Docker while ``capabilities`` has none.

    ``responses`` maps a command substring to ``(exit_code, output)``; the first match wins and
    unmatched commands succeed with empty output, except git's ``MERGE_HEAD`` check, which finds no merge, and
    ``rev-parse HEAD``, which prints ``HEAD_SHA``.
    """

    HEAD_SHA = "f" * 40

    def __init__(self, responses: dict[str, tuple[int, str]] | None = None) -> None:
        self.responses = dict(responses or {})
        self.responses.setdefault("rev-parse -q --verify MERGE_HEAD", (1, ""))
        self.responses.setdefault("rev-parse HEAD", (0, self.HEAD_SHA))
        self.sessions: dict[str, FakeSandboxSession] = {}
        self.calls: list[tuple[str, tuple]] = []
        self.commands: list[str] = []
        self.is_open = False
        self._failures: dict[str, Exception] = {}
        self._next_id = 0
        self.capabilities = SandboxCapabilities()
        self.version = SandboxVersion(version="v1.0.0")
        self.node_status = SandboxNodeStatus(runtime="runsc")
        self.browser_start_response = BrowserStartResponse(
            started=True, profile="empty", devtools_port=39222, browser_ws_path="/devtools/browser/guid"
        )
        self.browser_stop_response = BrowserStopResponse()

    @classmethod
    def opened(cls, responses: dict[str, tuple[int, str]] | None = None) -> FakeSandboxClient:
        client = cls(responses)
        client.is_open = True
        return client

    def add_running_session(self, session_id: str) -> str:
        """Register a running session without a logged ``start_session``, for tests that only need a live id."""
        self.sessions[session_id] = FakeSandboxSession(request=StartSessionRequest(base_image="python:3.12"))
        return session_id

    def fail(self, method: str, *, status: int | None = None, detail: str = "") -> None:
        """Make every later call to ``method`` fail with HTTP ``status``, or a transport error when ``status`` is None.

        The failed call is still logged; ``session_exists`` maps a 404 to ``False``.
        """
        if status is None:
            request = httpx.Request("POST", f"http://sandbox.test/{method}")
            self._failures[method] = httpx.ConnectError("connection refused", request=request)
        else:
            self._failures[method] = self._status_error(method, status, detail)

    def calls_to(self, method: str) -> list[tuple]:
        return [args for name, args in self.calls if name == method]

    def method_names(self) -> list[str]:
        return [name for name, _ in self.calls]

    def ran(self, needle: str) -> bool:
        return any(needle in command for command in self.commands)

    def _record(self, method: str, *args) -> None:
        if not self.is_open:
            raise AttributeError(f"{method} called on a closed sandbox client")
        self.calls.append((method, args))
        if (failure := self._failures.get(method)) is not None:
            raise failure

    @staticmethod
    def _status_error(method: str, status: int, detail: str) -> httpx.HTTPStatusError:
        request = httpx.Request("POST", f"http://sandbox.test/{method}")
        response = httpx.Response(status, json={"detail": detail}, request=request)
        return httpx.HTTPStatusError(str(status), request=request, response=response)

    def _require(self, method: str, session_id: str) -> FakeSandboxSession:
        if session_id not in self.sessions:
            raise self._status_error(method, 404, "Session not found")
        return self.sessions[session_id]

    async def open(self) -> FakeSandboxClient:
        if self.is_open:
            raise RuntimeError("FakeSandboxClient is already open")
        self.calls.append(("open", ()))
        self.is_open = True
        return self

    async def close(self) -> None:
        self.calls.append(("close", ()))
        self.is_open = False

    async def start_session(self, request: StartSessionRequest) -> str:
        self._record("start_session", request)
        if request.docker and not self.capabilities.docker:
            raise self._status_error(
                "start_session", 400, "docker requires a node with a Docker engine runtime, and no live node has one"
            )
        self._next_id += 1
        session_id = f"sess-{self._next_id}"
        self.sessions[session_id] = FakeSandboxSession(request=request, egress=request.egress)
        return session_id

    async def seed_session(
        self, session_id: str, repo_archive: bytes | None = None, repos_archive: bytes | None = None
    ) -> None:
        if repo_archive is None and repos_archive is None:
            raise ValueError("seed_session requires at least one archive")
        self._record("seed_session", session_id)
        session = self._require("seed_session", session_id)
        if session.repo_files is not None or session.repos_files is not None:
            return
        session.repo_files = _archive_members(repo_archive)
        session.repos_files = _archive_members(repos_archive)

    async def session_exists(self, session_id: str) -> bool:
        try:
            self._record("session_exists", session_id)
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code == 404:
                return False
            raise
        session = self.sessions.get(session_id)
        if session is None:
            return False
        session.state = "running"
        return True

    async def close_session(self, session_id: str, *, force: bool = False) -> None:
        self._record("close_session", session_id, force)
        if session_id not in self.sessions:
            return
        if force:
            del self.sessions[session_id]
        else:
            self.sessions[session_id].state = "stopped"

    async def update_egress(self, session_id: str, egress: EgressConfigRequest) -> None:
        self._record("update_egress", session_id, egress)
        session = self._require("update_egress", session_id)
        if session.request.egress is None:
            raise self._status_error("update_egress", 409, "Session has no egress proxy")
        session.egress = egress

    async def get_capabilities(self) -> SandboxCapabilities:
        self._record("get_capabilities")
        return self.capabilities

    async def get_version(self) -> SandboxVersion:
        self._record("get_version")
        return self.version

    async def get_node_status(self) -> SandboxNodeStatus:
        self._record("get_node_status")
        return self.node_status

    async def start_browser(
        self, session_id: str, request: BrowserStartRequest, extension_archive: bytes | None
    ) -> BrowserStartResponse:
        self._record("start_browser", session_id, request, extension_archive)
        return self.browser_start_response

    async def stop_browser(self, session_id: str, *, force: bool = False) -> BrowserStopResponse:
        self._record("stop_browser", session_id, force)
        return self.browser_stop_response

    def browser_cdp_url(self, session_id: str) -> str:
        return f"ws://sandbox.test/session/{session_id}/browser/cdp"

    def auth_headers(self) -> dict[str, str]:
        return {"X-API-KEY": "fake-key"}

    async def fs_write(self, session_id: str, request: FsWriteRequest) -> FsWriteResponse:
        self._record("fs_write", session_id, request.path)
        session = self._require("fs_write", session_id)
        if request.path.startswith("/workspace/.skills/"):
            session.skill_parts[request.path] = request.content
        return FsWriteResponse()

    async def run_commands(self, session_id: str, request: RunCommandsRequest) -> RunCommandsResponse:
        self._record("run_commands", session_id, tuple(request.commands))
        session = self._require("run_commands", session_id)
        session.state = "running"
        results: list[RunCommandResult] = []
        for command in request.commands:
            self.commands.append(command)
            exit_code, output = await self._execute(command)
            if exit_code == 0:
                self._place_skills(session, command)
            results.append(RunCommandResult(command=command, output=output, exit_code=exit_code))
            if request.fail_fast and exit_code != 0:
                break
        return RunCommandsResponse(results=results)

    async def _execute(self, command: str) -> tuple[int, str]:
        return next((answer for needle, answer in self.responses.items() if needle in command), (0, ""))

    @staticmethod
    def _place_skills(session: FakeSandboxSession, command: str) -> None:
        """Do to ``session.skills`` what ``command`` does to ``/workspace/skills``."""
        if "rm -rf /workspace/skills" in command:
            session.skills = {}
        for path in [path for path in session.skill_parts if f"gzip -dc {path} " in command]:
            with tarfile.open(fileobj=io.BytesIO(session.skill_parts.pop(path)), mode="r:gz") as tar:
                session.skills |= {member.name: tar.extractfile(member).read() for member in tar.getmembers()}


class ShellSandboxClient(FakeSandboxClient):
    """A ``FakeSandboxClient`` whose commands really run, in ``workspace`` in place of ``/workspace``."""

    def __init__(self, workspace: Path) -> None:
        super().__init__()
        self.is_open = True
        self._workspace = workspace

    async def _execute(self, command: str) -> tuple[int, str]:
        shell = ["sh", "-c", command.replace("/workspace", str(self._workspace))]
        done = await asyncio.to_thread(subprocess.run, shell, capture_output=True, text=True, check=False)  # noqa: S603
        return done.returncode, done.stdout + done.stderr


@dataclass
class FakeWorkspace:
    """A ``Workspace`` a test assembles from parts, disk-shaped until told otherwise: no shell, no session, always
    ready. ``authenticated_git`` hands back ``git``, ``download_file`` reads through ``backend`` as a disk read does,
    and ``for_repo`` hands back a copy sitting at the sibling's path."""

    backend: Any = field(default_factory=lambda: Mock(spec=BackendProtocol))
    git: Any = field(default_factory=AsyncMock)
    bash: Any = None
    session: Any = None
    browser: Any = None
    hooks: Any = None
    fs_permissions: Any = None
    skills: SkillBundle = field(default_factory=SkillBundle)
    skills_provisioning_errors: Any = ()
    plugins: Any = field(default_factory=lambda: SimpleNamespace(placed=(), unplaced=()))
    is_ready: bool = True
    repo_path: str = REPO_PATH

    async def authenticated_git(self) -> Any:
        return self.git

    async def aresolve_browser(self, site: Any) -> None:
        return None

    async def aplace_skills(self) -> None:
        return None

    async def aplace_plugins(self, plugins: Any) -> None:
        self.plugins = SimpleNamespace(placed=tuple(plugins), unplaced=())

    async def download_file(self, path: str, *, max_bytes: int) -> Any:
        (response,) = await self.backend.adownload_files([path])
        return response

    def for_repo(self, handle: Any) -> Any:
        return replace(self, repo_path=handle.workspace_path)


@dataclass
class FakeToolMediaStore:
    """A ``ToolMediaStore`` a test scripts: ``error`` makes ``astore`` raise; ``stored`` records each call. Ids are
    UUIDs (``uuid.UUID(int=n)`` for the n-th kept block) so the media URL reverses."""

    error: Exception | None = None
    stored: list[dict[str, Any]] = field(default_factory=list)
    max_bytes: int = 10 * 1024 * 1024

    async def astore(self, *, thread_id: str, tool_call_id: str, ordinal: int, mime_type: str, content: bytes) -> str:
        if self.error is not None:
            raise self.error
        self.stored.append({
            "thread_id": thread_id,
            "tool_call_id": tool_call_id,
            "ordinal": ordinal,
            "mime_type": mime_type,
            "content": content,
        })
        return str(uuid.UUID(int=len(self.stored)))


@dataclass
class FakeArtifactStore:
    """An ``ArtifactStore`` a test scripts: ``accepts`` answers ``aaccepts``, ``error`` makes ``astore`` and ``aread``
    raise, ``artifacts`` holds what ``aread`` finds by id, and ``asked`` / ``stored`` / ``read`` record the calls."""

    max_bytes: int = 10 * 1024 * 1024
    per_run_max: int = 20
    accepts: bool = True
    error: Exception | None = None
    artifacts: dict[str, ArtifactFile] = field(default_factory=dict)
    asked: list[str] = field(default_factory=list)
    stored: list[dict[str, Any]] = field(default_factory=list)
    read: list[tuple[str, str]] = field(default_factory=list)

    async def aaccepts(self, thread_id: str) -> bool:
        self.asked.append(thread_id)
        return self.accepts

    async def astore(
        self, *, thread_id: str, filename: str, content: bytes, title: str = "", artifact_id: str = ""
    ) -> str:
        if self.error is not None:
            raise self.error
        self.stored.append({
            "thread_id": thread_id,
            "filename": filename,
            "content": content,
            "title": title,
            "artifact_id": artifact_id,
        })
        return json.dumps({"status": "updated" if artifact_id else "published", "filename": filename})

    async def aread(self, *, thread_id: str, artifact_id: str) -> ArtifactFile:
        self.read.append((thread_id, artifact_id))
        if self.error is not None:
            raise self.error
        if artifact_id not in self.artifacts:
            raise ArtifactError(f"this session has no artifact '{artifact_id}'.")
        return self.artifacts[artifact_id]


def _archive_members(archive: bytes | None) -> frozenset[str] | None:
    if archive is None:
        return None
    with tarfile.open(fileobj=io.BytesIO(archive), mode="r:gz") as tf:
        return frozenset(member.name for member in tf.getmembers() if member.isfile())


@pytest.fixture
def chmod():
    """Change a path's mode for the test, restoring it afterwards so ``tmp_path`` can be cleaned up."""
    if os.geteuid() == 0:
        pytest.skip("root reads and lists directories regardless of their mode")
    restore: list[tuple[Path, int]] = []

    def _chmod(path: Path, mode: int) -> None:
        restore.append((path, path.stat().st_mode))
        path.chmod(mode)

    yield _chmod
    for path, mode in reversed(restore):
        path.chmod(mode)


def write_skill(root: Path, name: str, description: str, files: dict[str, str] | None = None) -> None:
    """Write the skill ``name`` under ``root``, plus ``files`` by their path in the skill."""
    (root / name).mkdir(parents=True)
    (root / name / "SKILL.md").write_text(f"---\nname: {name}\ndescription: {description}\n---\n\n# {name}\n")
    for path, content in (files or {}).items():
        (root / name / path).parent.mkdir(parents=True, exist_ok=True)
        (root / name / path).write_text(content)


def folder_catalog(root: Path) -> SkillCatalog:
    """The catalog of a run whose skills are the folders of ``root``."""
    folder = FolderSkills(root, SkillOrigin.BUILTIN)
    return SkillCatalog(folder.skills, tuple(folder.warnings))


def disabled_catalog(catalog: SkillCatalog) -> SkillCatalog:
    """``catalog`` with every skill of it Disabled."""
    return replace(catalog, entries=tuple(replace(skill, status=LoadStatus.DISABLED) for skill in catalog.entries))


@pytest.fixture
def worker_shutdown():
    """``core.worker_shutdown``, with any shutdown the test requests withdrawn after it."""
    from core import worker_shutdown

    yield worker_shutdown
    worker_shutdown._requested.clear()


@pytest.fixture
def skill_roots(tmp_path, monkeypatch) -> tuple[Path, Path]:
    """Point the built-in and custom global skill roots at empty temp dirs."""
    builtin, custom = tmp_path / "builtin", tmp_path / "custom"
    builtin.mkdir()
    custom.mkdir()
    monkeypatch.setattr("skills.catalog.BUILTIN_SKILLS_PATH", builtin)
    monkeypatch.setattr("skills.conf.settings.CUSTOM_SKILLS_PATH", custom)
    return builtin, custom


def pytest_collection():
    gc.disable()


def pytest_collection_finish():
    """Collecting makes hundreds of thousands of objects that live as long as the run: no pass over them frees any."""
    gc.freeze()
    gc.enable()


@pytest.fixture(scope="session")
def migrated_database(request) -> MigratedDatabase:
    return MigratedDatabase(request.config.cache.mkdir("migrated_database"))


@pytest.fixture(scope="session")
def django_db_modify_db_settings(
    django_db_modify_db_settings, migrated_database, django_db_use_migrations, django_db_createdb
):
    """The database is loaded from the last run's; ``--create-db`` applies the migrations again."""
    if django_db_createdb or not django_db_use_migrations:
        yield
        return
    with migrated_database.loaded_by_migrate():
        yield


@pytest.fixture(scope="session")
def django_db_setup(django_db_setup, django_db_blocker, migrated_database):
    with django_db_blocker.unblock():
        migrated_database.keep()
    with migrated_database.restored_after_transactional_tests():
        yield


@pytest.fixture
def migrate_from_empty(transactional_db, migrated_database):
    """Call with ``(app label, migration name)`` pairs to test the migration that comes next. The test need not put
    anything back."""
    return migrated_database.migrate_from_empty


@pytest.fixture(autouse=True, scope="session")
def _git_without_user_or_system_config():
    """Git reads no user or system config here: a machine's ``git lfs install`` would filter and hook the repositories
    the tests build."""
    with pytest.MonkeyPatch.context() as patch_env:
        patch_env.setenv("GIT_CONFIG_GLOBAL", os.devnull)
        patch_env.setenv("GIT_CONFIG_NOSYSTEM", "1")
        yield


@pytest.fixture(autouse=True, scope="session")
def _no_compiled_catalogs():
    """DAIV's compiled catalogs are ignored, as in CI, where none exist: ``make compilemessages`` and the local stack
    leave them in a checkout. A test that needs translations installs ``translation_stub.catalog``."""
    load = DjangoTranslation._new_gnu_trans

    def load_others(self, localedir, use_null_fallback=True):
        if Path(localedir).is_relative_to(settings.PROJECT_DIR):
            return NullTranslations()
        return load(self, localedir, use_null_fallback)

    with patch.object(DjangoTranslation, "_new_gnu_trans", load_others):
        yield


@pytest.fixture(autouse=True)
def _clear_model_caches():
    # Provider/WebFetchAuthHeader/SiteConfiguration invalidate via
    # transaction.on_commit; @pytest.mark.django_db tests roll back without
    # committing, so the LocMem cache would otherwise leak state between tests.
    keys = (PROVIDERS_CACHE_KEY, SITE_CONFIGURATION_CACHE_KEY, WEB_FETCH_AUTH_HEADERS_CACHE_KEY, CAPABILITIES_CACHE_KEY)
    for key in keys:
        cache.delete(key)
    yield
    for key in keys:
        cache.delete(key)


@pytest.fixture(autouse=True)
def _drain_provider_health_jobs():
    yield
    provider_health._executor.submit(lambda: None).result()


@pytest.fixture(autouse=True)
def _clear_docker_secret_cache():
    from core.site_settings import _docker_secret_cache

    _docker_secret_cache.clear()
    yield
    _docker_secret_cache.clear()


@pytest.fixture(autouse=True)
def _clear_site_settings_overrides():
    # ``site_settings`` resolves every field through ``__getattr__`` and holds no
    # instance state, so ``site_settings.__dict__`` should be empty. But
    # ``monkeypatch.setattr(site_settings, <field>, ...)`` reads the *computed*
    # value as the "old" one and restores it as a real instance attribute on
    # undo — which then shadows ``__getattr__`` for every later test (e.g. an
    # env-locked thinking level silently resolves to the stale override).
    # Drop any such leaked attributes so each test starts from a clean singleton.
    from core.site_settings import site_settings

    site_settings.__dict__.clear()
    yield
    # Note: no teardown clear — the setup clear at the start of the next test
    # removes any leaked attributes. A teardown clear here ran before
    # ``monkeypatch.undo()`` in newer pytest/plugin versions, causing the
    # ``delattr`` in undo to fail with ``AttributeError`` because the key
    # was already gone. The setup clear is sufficient for isolation.


@pytest.fixture(autouse=True, scope="session")
def _postgres_row_lock_rules():
    """Refuse ``select_for_update()`` over a nullable outer join, as PostgreSQL does and SQLite (which drops
    ``FOR UPDATE``) cannot."""
    original = SQLCompiler.as_sql

    def as_sql(self, *args, **kwargs):
        compiled = original(self, *args, **kwargs)
        query = self.query
        if (
            query.select_for_update
            and not query.select_for_update_of
            and any(getattr(join, "join_type", None) == LOUTER for join in query.alias_map.values())
        ):
            raise NotSupportedError("FOR UPDATE cannot be applied to the nullable side of an outer join")
        return compiled

    with patch.object(SQLCompiler, "as_sql", as_sql):
        yield


@pytest.fixture
def make_auth_header() -> Callable[[str, str, str], WebFetchAuthHeader]:
    """Factory for creating ``WebFetchAuthHeader`` rows in tests.

    ``header_value`` is an :class:`EncryptedFieldDescriptor`, not a Django
    field, so it must be set after construction rather than passed to
    ``__init__``.
    """

    def _make(domain: str, header_name: str, header_value: str) -> WebFetchAuthHeader:
        row = WebFetchAuthHeader(domain=domain, header_name=header_name)
        row.header_value = header_value
        row.save()
        return row

    return _make


@pytest.fixture(autouse=True)
def _no_repo_access_backstop():
    """Neutralize the repository-access backstop across the unit suite.

    ``Activity.objects.visible_to`` routes through ``codebase.authorization`` on every
    read surface. Its backstop probe would enqueue ``sync_repository_access_cron_task``,
    which the ImmediateBackend runs synchronously against a mocked client. Patch the
    enqueue helper to a no-op and clear the once-a-minute probe marker for determinism.

    ``test_authorization.py`` re-patches the same target in a more specific autouse
    fixture it asserts on; nested patches of one target are safe.
    """
    cache.delete("repo-access:backstop-probe")
    with patch("codebase.authorization._enqueue_sync", lambda: None):
        yield


@pytest.fixture
def fake_dns(monkeypatch) -> FakeDNS:
    return FakeDNS().install(monkeypatch)


@pytest.fixture
def fake_network(monkeypatch) -> FakeNetwork:
    return FakeNetwork().install(monkeypatch)


@pytest.fixture
def hung_dns(monkeypatch):
    """Every DNS lookup hangs until the test ends, then fails."""
    release = threading.Event()

    def getaddrinfo(*args, **kwargs):
        release.wait(5)
        raise socket.gaierror(socket.EAI_AGAIN, "Temporary failure in name resolution")

    monkeypatch.setattr(socket, "getaddrinfo", getaddrinfo)
    yield
    release.set()


@pytest.fixture
def allow_internal_networks(monkeypatch) -> Callable[..., None]:
    """Call with networks such as ``"10.0.0.0/8"`` to set the ``allowed_internal_networks`` site setting."""

    def allow(*networks: str) -> None:
        # setitem, not setattr: setattr reads the current value first, which queries the database.
        networks_setting = tuple(parse_network(network) for network in networks)
        monkeypatch.setitem(site_settings.__dict__, "allowed_internal_networks", networks_setting)

    return allow


@pytest.fixture
def thread_connection(monkeypatch):
    """``open`` opens the calling thread's database connection, whose close ``close`` then records."""
    close = Mock()

    def open_connection():
        connections["default"].ensure_connection()
        monkeypatch.setattr(connections["default"], "close", close)

    return SimpleNamespace(open=open_connection, close=close)


@pytest.fixture
def admin_user(db):
    return AccountUser.objects.create_user(
        username="admin",
        email="admin@test.com",
        password="testpass123",  # noqa: S106
        role=Role.ADMIN,
    )


@pytest.fixture
def member_user(db):
    return AccountUser.objects.create_user(
        username="member",
        email="member@test.com",
        password="testpass123",  # noqa: S106
        role=Role.MEMBER,
    )


@pytest.fixture(params=[GitPlatform.GITLAB, GitPlatform.GITHUB], ids=str)
def platform(request):
    """The connected git platform, each in turn."""
    with patch.object(codebase_settings, "CLIENT", request.param):
        yield request.param


@pytest.fixture
def service_account(db):
    """A service account named RT, created as ``ServiceAccountCreateView`` creates one."""
    return AccountUser.objects.create_service_account("RT")


@pytest.fixture
def model_providers(db):
    """Providers a default model can name: ``openrouter`` serves, ``off`` is disabled and ``nokey`` has no API key."""
    Provider.objects.filter(slug__in=["openrouter", "off", "nokey"]).delete()
    rows = {
        "openrouter": {"api_key": "sk-test", "is_enabled": True},
        "off": {"api_key": "sk-test", "is_enabled": False},
        "nokey": {"api_key": "", "is_enabled": True},
    }
    for slug, fields in rows.items():
        Provider.objects.create(slug=slug, provider_type=ProviderType.OPENROUTER, **fields)
    Provider.invalidate_cache()
    yield
    Provider.invalidate_cache()


@pytest.fixture
def admin_client(admin_user):
    client = Client()
    client.force_login(admin_user)
    return client


@pytest.fixture
def member_client(member_user):
    client = Client()
    client.force_login(member_user)
    return client


def emailed_code():
    """The one-time code in the last email sent."""
    return re.search(r"\b[A-Z0-9]{4}-[A-Z0-9]{4}\b", mail.outbox[-1].body).group()


def sign_in_by_code(client, email):
    client.post(reverse("account_request_login_code"), {"email": email})
    return client.post(reverse("account_confirm_login_code"), {"code": emailed_code()})


def create_passkey(user, name="My key"):
    return Authenticator.objects.create(
        user=user, type=Authenticator.Type.WEBAUTHN, data={"name": name, "credential": {}}
    )


def sign_in_by_passkey(client, passkey):
    with patch("allauth.mfa.webauthn.forms.LoginWebAuthnForm.clean_credential", return_value=passkey):
        return client.post(reverse("mfa_login_webauthn"), {"credential": '{"id": "passkey"}'})


def choose_language(user, code):
    user.language = code
    user.save(update_fields=["language"])


@pytest.fixture
def portuguese_default(monkeypatch):
    monkeypatch.setenv("DAIV_LANGUAGE", "pt")


@pytest.fixture(autouse=True)
def mock_settings(monkeypatch):
    """Fixture to mock secret tokens for testing.

    Sets environment variables so that ``site_settings`` resolves API keys
    without hitting the database.  Pydantic-only settings (codebase, webhooks)
    are patched directly.
    """
    monkeypatch.setenv("DAIV_SANDBOX_API_KEY", "test-key")
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-key")

    with (
        patch.object(webhooks_settings, "GITLAB_WEBHOOK_SECRET", SecretStr("test_secret")),
        patch.object(webhooks_settings, "GITHUB_WEBHOOK_SECRET", SecretStr("test_secret")),
        patch.object(codebase_settings, "CLIENT", GitPlatform.GITLAB),
    ):
        yield codebase_settings


async def _do_nothing(*args, **kwargs) -> None:
    """Stand in for a task's ``aenqueue``."""


@pytest.fixture
def runs_end_unannounced():
    """For a batch where one run fails while another is saved: the announcement reads the runs from a thread of its own,
    and SQLite refuses the save meanwhile."""
    with patch("sessions.managers.RunManager._announce_finished"):
        yield


@pytest.fixture(autouse=True, scope="session")
def _no_titling_tasks():
    """Stub the titling tasks so the ImmediateBackend doesn't fire real LLM calls.

    Tests that exercise titling itself import the tasks' ``.func``, so they bypass this patch; one that asserts on the
    enqueue requests ``mock_generate_title_task``.

    Patching the module-level binding at each import site (rather than the frozen
    ``Task`` instance) avoids ``patch.object`` teardown issues on slotted dataclasses.
    """
    stub = SimpleNamespace(aenqueue=_do_nothing)
    with (
        patch("chat.api.threads.generate_title_task", stub),
        patch("sessions.services.generate_batch_title_task", stub),
    ):
        yield


@pytest.fixture
def mock_generate_title_task():
    """The batch titling task, to assert on."""
    with patch("sessions.services.generate_batch_title_task") as task:
        task.aenqueue = AsyncMock(return_value=None)
        yield task


@pytest.fixture(autouse=True, scope="session")
def _no_session_archive():
    """Stub the executor's archive and restore steps so the suite's runs neither write nor read ``SessionArchive``
    rows; ``tests/unit_tests/sessions/test_archive.py`` tests ``sessions.archive`` itself."""

    async def skip(*args, **kwargs) -> bool:
        return False

    with patch("sessions.executor.run.aarchive_thread", skip), patch("sessions.executor.run.arestore_thread", skip):
        yield


@pytest.fixture
def session_archive():
    """The executor's archive and restore steps, to assert on."""
    with (
        patch("sessions.executor.run.aarchive_thread", new=AsyncMock(return_value=False)) as archive,
        patch("sessions.executor.run.arestore_thread", new=AsyncMock(return_value=False)) as restore,
    ):
        yield SimpleNamespace(archive=archive, restore=restore)


def _make_repo_client() -> Mock:
    """A client that answers every abstract method of ``RepoClient`` with a reasonable default."""
    mock_client = Mock(spec=RepoClient)

    # Set up commonly used properties and methods with reasonable defaults
    mock_client.current_user = User(id=1, username="test-user", name="Test User")
    mock_client.codebase_url = "https://test-repo.com"
    mock_client.git_platform = GitPlatform.GITLAB

    # Mock basic repository operations
    mock_client.get_repository.return_value = Repository(
        pk=1,
        slug="test/test-repo",
        name="test-repo",
        default_branch="main",
        git_platform=GitPlatform.GITLAB,
        clone_url="https://test-repo.com",
        html_url="https://test-repo.com",
    )
    mock_client.list_repositories.return_value = []
    mock_client.list_repository_members.return_value = []
    mock_client.get_repository_languages.return_value = {}
    mock_client.get_repository_file.return_value = None

    # Mock repository modification operations
    mock_client.set_repository_webhooks.return_value = True

    # Mock issue operations
    mock_client.get_issue.return_value = Mock()
    mock_client.create_issue_comment.return_value = None
    mock_client.create_issue_emoji.return_value = None
    mock_client.get_issue_note.return_value = Mock()

    # Mock merge request operations
    merge_request = MergeRequest(
        repo_id="test/test-repo",
        merge_request_id=1,
        source_branch="feature/test",
        target_branch="main",
        title="Test merge request",
        description="Test merge request description",
        labels=["daiv"],
        web_url="https://test-repo.com/merge_requests/1",
        sha="testsha",
        author=mock_client.current_user,
    )
    mock_client.update_or_create_merge_request.return_value = merge_request
    mock_client.update_merge_request.return_value = merge_request
    mock_client.get_merge_request.return_value = merge_request
    mock_client.get_merge_request_note.return_value = Mock()
    mock_client.create_merge_request_comment.return_value = None
    mock_client.create_merge_request_note_emoji.return_value = None
    mock_client.get_merge_request_commits.return_value = []
    mock_client.get_bot_commit_email.return_value = "daiv@users.noreply.gitlab.com"
    mock_client.set_review_check.return_value = None

    # Mock load_repo to return a temporary directory context manager
    @contextmanager
    def mock_load_repo(repo_id: str, sha: str):
        with TemporaryDirectory() as temp_dir:
            yield Path(temp_dir)

    mock_client.load_repo = mock_load_repo

    return mock_client


@pytest.fixture(autouse=True)
def _repo_client_factory():
    """Answer ``RepoClient.create_instance`` with one mock client per test, built when something first asks for it.

    The factory keeps the real, argument-less signature, so a caller that tries to pick a platform fails here too.
    """
    make_client = functools.cache(_make_repo_client)
    with (
        patch.object(RepoClient, "create_instance", Mock(side_effect=lambda: make_client())),
        patch.object(RepoClient, "create_no_wait_instance", Mock(side_effect=lambda: make_client())),
    ):
        yield make_client


@pytest.fixture
def mock_repo_client(_repo_client_factory) -> Mock:
    """The client ``RepoClient.create_instance`` answers with in this test."""
    return _repo_client_factory()


@pytest.fixture(autouse=True, scope="session")
def mock_repo_authorization():
    """Grant repository access by default.

    The authorization layer has its own tests (tests/unit_tests/codebase/test_authorization.py);
    every other test gets an allow-all so pre-authorization behavior is preserved. Tests that
    exercise denial re-patch the same name inside their own ``with`` block (the inner patch wins).

    Note: ``search_viewable_repositories`` / ``asearch_viewable_repositories`` are intentionally
    NOT patched here — they are catalog-backed DB queries. Tests that hit the search API, repo
    picker, or MCP ``list_repositories`` must seed ``RepositoryCatalog`` rows or patch the query
    themselves; otherwise they will see ``[]`` against an empty test catalog.
    """

    def allow(*args, **kwargs) -> bool:
        return True

    def every_repo(user, ids) -> set[str]:
        return set(ids)

    with (
        patch("sessions.admission.assert_can_run", lambda *args, **kwargs: None),
        patch("sessions.page_state.runnable_repo_ids", every_repo),
        patch("dashboard.sidebar.runnable_repo_ids", every_repo),
        patch("sessions.api.views.can_run", allow),
        patch("codebase.views.can_view", allow),
        patch("chat.api.views.can_view", allow),
        patch("memory.views.can_view", allow),
        patch("memory.views.viewable_repo_ids", every_repo),
    ):
        yield


@pytest.fixture
def database_task_backend(settings):
    """Swap the suite's immediate backend for the database one production enqueues through."""
    settings.TASKS = {
        "default": {**settings.TASKS["default"], "BACKEND": "core.backends.deduplicating.DeduplicatingDatabaseBackend"}
    }


SAMPLE_QUESTION_PAYLOAD = {
    "questions": [
        {
            "header": "Database",
            "question": "Which database engine should the project move to?",
            "options": [
                {"label": "PostgreSQL", "description": "Keep a relational store with the richest Django support."},
                {"label": "SQLite", "description": "Single-file database, simplest to run."},
            ],
            "multi_select": False,
        }
    ]
}


def ask_user_question_messages(payload: dict | None = None) -> list:
    """The tail a turn leaves when it ends on a question: the call, its delivery, and the close message."""
    from automation.agent.questions import ASK_USER_QUESTION_TOOL_NAME, QUESTION_DELIVERED, render_questions

    payload = payload or SAMPLE_QUESTION_PAYLOAD
    return [
        AIMessage(content="", tool_calls=[{"id": "ask-1", "name": ASK_USER_QUESTION_TOOL_NAME, "args": payload}]),
        ToolMessage(content=QUESTION_DELIVERED, tool_call_id="ask-1", name=ASK_USER_QUESTION_TOOL_NAME),
        AIMessage(content=render_questions(payload)),
    ]


def progress_update_messages() -> list:
    """Two steps the agent wrote an update with, each on the message that calls its tool."""
    return [
        AIMessage(content="I'll run the tests first.", tool_calls=[{"id": "c1", "name": "bash", "args": {}}]),
        ToolMessage(content="output", tool_call_id="c1", name="bash"),
        AIMessage(content="The parser is at fault.", tool_calls=[{"id": "c2", "name": "bash", "args": {}}]),
        ToolMessage(content="output", tool_call_id="c2", name="bash"),
    ]


OPENROUTER_CACHE_SETTINGS = {"extra_body": {"cache_control": {"type": "ephemeral", "ttl": "5m"}}}


async def model_attempts_with_failing_primary(middleware: list, primary) -> list[tuple[Any, dict]]:
    """Each attempt's ``(model, model_settings)`` when ``primary`` fails under ``middleware``'s fallback and caching.

    Only those two hooks run, nested as ``create_agent`` nests them (first listed outermost).
    """
    from functools import partial

    from langchain.agents.middleware import ModelFallbackMiddleware, ModelRequest, ModelResponse
    from langchain_core.messages import HumanMessage

    from automation.agent.middlewares.prompt_cache import AnthropicPromptCachingMiddleware

    attempts: list[tuple[Any, dict]] = []

    async def call_model(request: ModelRequest) -> ModelResponse:
        attempts.append((request.model, request.model_settings))
        if request.model is primary:
            raise RuntimeError("primary model unavailable")
        return ModelResponse(result=[AIMessage(content="ok")])

    handler = call_model
    for hook in reversed([
        m for m in middleware if isinstance(m, ModelFallbackMiddleware | AnthropicPromptCachingMiddleware)
    ]):
        handler = partial(hook.awrap_model_call, handler=handler)
    await handler(
        ModelRequest(model=primary, messages=[HumanMessage(content="hi")], state={"messages": []}, runtime=Mock())
    )
    return attempts


class FakeAsyncRedis:
    def __init__(self):
        self.streams: dict[str, list[tuple[str, dict]]] = {}
        self.kv: dict[str, str] = {}
        self.ttls: dict[str, int] = {}
        self._seq = 0

    async def xadd(self, key, fields, maxlen=None, approximate=False):
        self._seq += 1
        entry_id = f"{self._seq}-0"
        self.streams.setdefault(key, []).append((entry_id, {k: str(v) for k, v in fields.items()}))
        return entry_id

    async def xread(self, streams, count=None, block=None):
        # Yield control so a concurrently running writer task can make progress
        # before we report "nothing new" (the stand-in for a block timeout).
        await asyncio.sleep(0)
        out = []
        for key, last_id in streams.items():
            entries = [e for e in self.streams.get(key, []) if self._after(e[0], last_id)]
            if count:
                entries = entries[:count]
            if entries:
                out.append((key, entries))
        return out

    @staticmethod
    def _after(entry_id: str, last_id: str) -> bool:
        def parse(i: str) -> tuple[int, int]:
            a, _, b = i.partition("-")
            return (int(a), int(b or 0))

        return parse(entry_id) > parse(last_id)

    async def expire(self, key, ttl):
        self.ttls[key] = ttl
        return True

    async def set(self, key, value, ex=None):
        self.kv[key] = str(value)
        return True

    async def get(self, key):
        return self.kv.get(key)

    async def delete(self, *keys):
        return sum(self.streams.pop(key, None) is not None for key in keys)

    def pipeline(self, transaction=True):
        return _FakePipeline(self)


class _FakePipeline:
    """Minimal async-pipeline stand-in: buffers commands and replays them against
    the parent fake on ``execute`` (matches how ``relay._append`` batches XADD +
    EXPIRE into one round-trip). Command methods return ``self`` for chaining and
    are not awaited, mirroring redis.asyncio's buffered pipeline."""

    def __init__(self, redis: FakeAsyncRedis):
        self._redis = redis
        self._ops: list[tuple[str, tuple, dict]] = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    def xadd(self, *args, **kwargs):
        self._ops.append(("xadd", args, kwargs))
        return self

    def expire(self, *args, **kwargs):
        self._ops.append(("expire", args, kwargs))
        return self

    async def execute(self):
        return [await getattr(self._redis, name)(*args, **kwargs) for name, args, kwargs in self._ops]


@pytest.fixture
def fake_redis():
    """Route every relay call through an in-memory fake."""
    fake = FakeAsyncRedis()
    with patch("sessions.live.relay.get_redis", return_value=fake):
        yield fake


@pytest.fixture
def page_visitors(db) -> dict[str, Client]:
    """A client for each kind of visitor: nobody, a member and an admin, both with an id past 1000."""
    clients = {"anonymous": Client(raise_request_exception=False)}
    for number, role in enumerate((Role.MEMBER, Role.ADMIN)):
        user = AccountUser.objects.create_user(
            username=role.value, email=f"{role.value}@example.com", role=role, pk=FIRST_PK + number
        )
        clients[role.value] = Client(raise_request_exception=False)
        clients[role.value].force_login(user)
    return clients


@pytest.fixture
def page_objects(page_visitors, mock_repo_client, monkeypatch):
    """One of each object a page is about, the member's, with the services that pages read from standing in."""
    # daivagent.com serves every page there is; another install has no privacy notice.
    monkeypatch.setattr(core_settings, "EXTERNAL_URL", HttpUrl(f"https://{PROJECT_HOST}"))
    mock_repo_client.list_branches.return_value = [LONG]
    cache.set(CAPABILITIES_CACHE_KEY, UNREACHABLE)
    with patch("sessions.hydration.open_checkpointer") as checkpointer:
        checkpointer.return_value.__aenter__.return_value.aget_tuple = AsyncMock(return_value=None)
        yield PageObjects(
            owner=AccountUser.objects.get(pk=FIRST_PK),
            service_account=AccountUser.objects.create_service_account("Crawler"),
        )
    cache.clear()
