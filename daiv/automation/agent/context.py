import asyncio
import logging
import sys
import threading
from collections.abc import AsyncGenerator, Awaitable, Callable, Generator, Iterable  # noqa: TC003
from contextlib import ExitStack, asynccontextmanager, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from functools import partial
from time import monotonic
from typing import TYPE_CHECKING, Any, Protocol, cast, runtime_checkable

from asgiref.sync import sync_to_async
from git import Repo  # noqa: TC002
from sandbox_envs.spec import SandboxSpec  # noqa: TC002

from automation.agent.constants import EXTRA_REPOS_PATH
from automation.agent.references import ExternalRef, assemble_run_references  # noqa: TC001
from codebase.base import GitPlatform, Issue, MergeRequest, Repository, Scope  # noqa: TC001
from codebase.clients import RepoClient
from codebase.clients.base import GitEgressCredential  # noqa: TC001
from codebase.exceptions import CloneRefNotFoundError
from codebase.repo_config import RepositoryConfig  # noqa: TC001
from codebase.utils import get_repo_ref
from core.sandbox.client import DAIVSandboxClient

if TYPE_CHECKING:
    from collections.abc import Sequence


logger = logging.getLogger("daiv.agent")


@runtime_checkable
class CredentialSource(Protocol):
    """Mints every repository's git egress credential, main first and one slot per repository (``None`` where it has
    none). A failed mint raises, unless ``keep_going``: then it is logged and its slot is ``None``."""

    def __call__(self, *, keep_going: bool = False) -> Awaitable[list[GitEgressCredential | None]]: ...


@dataclass(frozen=True)
class ExtraRepo:
    """A repository a session opens beside its main one; an empty ``ref`` means its default branch."""

    repo_id: str
    ref: str = ""


class WorkerClone:
    """The worker's clone of one repository: handed in already taken, or taken on first read when the run may never
    need it (a warm sandbox already holds its checkout). A fresh sandbox's seed reads each clone from its own
    thread."""

    def __init__(
        self, take: Callable[[], Repo] | None = None, *, repo: Repo | None = None, seconds: float | None = None
    ) -> None:
        self._take = take
        self._repo = repo
        self.seconds = seconds
        """How long taking the clone took, ``None`` until it is taken."""
        self._lock = threading.Lock()

    @property
    def repo(self) -> Repo:
        if self._repo is not None:
            return self._repo
        with self._lock:
            if self._repo is None:
                if self._take is None:
                    raise RuntimeError("A worker clone needs its repository or a way to take it")
                started = monotonic()
                self._repo, self._take = self._take(), None
                self.seconds = monotonic() - started
            return self._repo


async def wait_out(tasks: Iterable[asyncio.Future[Any]]) -> None:
    """Wait for ``tasks`` even when the caller is cancelled meanwhile, then re-raise that cancellation."""
    cancelled: asyncio.CancelledError | None = None
    while pending := {task for task in tasks if not task.done()}:
        try:
            await asyncio.wait(pending)
        except asyncio.CancelledError as exc:
            cancelled = exc
    if cancelled is not None:
        try:
            raise cancelled
        finally:
            del cancelled


async def in_threads[T](*calls: Callable[[], T]) -> list[T]:
    """Run each of ``calls`` in its own thread and return their results in order, raising the first failure.

    Returns only once every call has finished, even when a call failed or the caller is cancelled (re-raised after):
    a thread cannot be stopped, and a clone it is still taking would otherwise enter a clone stack already unwound.
    """
    tasks = [asyncio.ensure_future(asyncio.to_thread(call)) for call in calls]
    await wait_out(tasks)
    return [task.result() for task in tasks]


@dataclass(frozen=True)
class RepoHandle:
    """Bindings for a single repository within a RuntimeCtx."""

    repo_id: str
    client: RepoClient = field(compare=False, repr=False)
    """The run's platform client, built or handed in once by :func:`set_runtime_ctx`: the agent's client calls go
    through it rather than through ``RepoClient.create_instance``."""
    repository: Repository
    clone: WorkerClone = field(compare=False, repr=False)
    config: RepositoryConfig
    ref: str
    """The branch/ref actually checked out — may differ from the requested ref when a
    vanished branch triggered a fallback to the default branch."""
    current_ref: str
    """The clone's branch, or its commit sha when HEAD is detached, recorded once at clone time. Unlike ``ref`` it is
    never a tag name. Read this, not the clone's live HEAD, which a sandbox run's git never moves."""
    head_detached: bool
    """Whether the clone's HEAD named no branch (``ref`` was a tag or a commit)."""

    @property
    def gitrepo(self) -> Repo:
        """The worker's clone, taken now if it was deferred: blocking, so async callers read it from a thread."""
        return self.clone.repo

    @property
    def clone_seconds(self) -> float | None:
        """How long the worker took to clone the repository, ``None`` when the run never needed the clone; both
        attempts count when the fallback ran."""
        return self.clone.seconds


def extra_repo_path(handle: RepoHandle) -> str:
    """Where one of the run's extra repositories sits in ``/workspace``."""
    return f"{EXTRA_REPOS_PATH}/{handle.repository.slug}"


@dataclass(frozen=True)
class RuntimeCtx:
    """Per-run context. Holds the run's repository handles plus shared agent-level state.

    ``repos[0]`` is the main repository, which drives the run; the rest are the session's extra repositories.
    The forwarding properties (``repository``, ``gitrepo``, ``git_platform``, ``config``) read the main handle.
    """

    bot_username: str
    repos: tuple[RepoHandle, ...] = ()
    sandbox: SandboxSpec | None = None
    """The environment's resolved sandbox spec; the run's ``SandboxSession`` adds the git-platform rule to its
    egress."""
    sandbox_client: DAIVSandboxClient | None = field(default=None, compare=False, repr=False)
    """The run's sandbox transport: opened by :func:`set_runtime_ctx` for an enabled sandbox and closed with it."""
    credential_source: CredentialSource | None = field(default=None, compare=False, repr=False)
    """Mints every repository's git egress credential, main first and one per repository (``None`` where it has none),
    for the run's sandbox session; ``None`` without a sandbox. Each call mints anew, so the session gets any token the
    clone's self-heal re-minted."""
    scope: Scope | None = None
    issue: Issue | None = None
    merge_request: MergeRequest | None = None
    references: tuple[ExternalRef, ...] = ()
    """External work items this run addresses; rendered into the MR description and commit
    trailers by the publisher. Includes the derived platform issue ref for issue-scoped runs."""
    acting_user_id: int | None = None
    """The DAIV user who triggered this run, when known; outside issue-scoped runs, the new merge request's
    assignee. ``None`` for webhook-triggered runs (issue/MR labels)."""

    def __post_init__(self) -> None:
        if not isinstance(self.repos, tuple):
            object.__setattr__(self, "repos", tuple(self.repos))
        if not isinstance(self.references, tuple):
            object.__setattr__(self, "references", tuple(self.references))
        if not self.repos:
            raise ValueError("RuntimeCtx needs at least one repository handle")

    @property
    def repo(self) -> RepoHandle:
        return self.repos[0]

    @property
    def extra_repos(self) -> tuple[RepoHandle, ...]:
        return self.repos[1:]

    @property
    def repository(self) -> Repository:
        return self.repo.repository

    @property
    def gitrepo(self) -> Repo:
        return self.repo.gitrepo

    @property
    def git_platform(self) -> GitPlatform:
        return self.repo.client.git_platform

    @property
    def config(self) -> RepositoryConfig:
        return self.repo.config


runtime_ctx: ContextVar[RuntimeCtx | None] = ContextVar[RuntimeCtx | None]("runtime_ctx", default=None)


@contextmanager
def _load_repo_with_optional_fallback(
    repo_client: RepoClient, repository: Repository, ref: str, default_branch: str, fallback: bool
) -> Generator[tuple[Repo, str]]:
    """Clone ``repository`` at ``ref``; on a vanished ref, optionally retry on ``default_branch``.

    Yields ``(repo, effective_ref)``. The clone is acquired inside the ``try/except`` but the
    ``yield`` sits OUTSIDE it, so only a clone-acquisition failure can reach the except — an
    exception raised by the yielded body is thrown back at the ``yield`` (via ``gen.throw()``)
    and unwinds the ``finally`` teardown, never the fallback branch. When ``fallback`` is False,
    or the missing ref already *is* the default branch, the ``CloneRefNotFoundError`` propagates.
    """
    try:
        cm = repo_client.load_repo(repository, sha=ref)
        repo = cm.__enter__()
        effective_ref = ref
    except CloneRefNotFoundError:
        if not fallback or ref == default_branch:
            raise
        logger.warning(
            "Clone of %s failed because ref %r no longer exists on the remote; falling back to the default branch %r.",
            repository.slug,
            ref,
            default_branch,
        )
        cm = repo_client.load_repo(repository, sha=default_branch)
        repo = cm.__enter__()
        effective_ref = default_branch
    try:
        yield repo, effective_ref
    finally:
        cm.__exit__(*sys.exc_info())


def _clone_handle(
    clones: ExitStack,
    repo_client: RepoClient,
    repo_id: str,
    repository: Repository,
    config: RepositoryConfig,
    ref: str,
    *,
    fallback: bool,
    defer: bool,
) -> RepoHandle:
    """Clone ``repository`` at ``ref`` for as long as ``clones`` stays open, and bind it into a handle.

    With ``defer``, a ``ref`` the platform confirms is a branch is cloned only when something reads the clone; a tag
    or a missing branch is cloned now, which tells them apart and runs the fallback.
    """
    if defer and repo_client.probe_branch(repository, ref):
        clone = WorkerClone(lambda: clones.enter_context(repo_client.load_repo(repository, sha=ref)))
        effective_ref, current_ref, head_detached = ref, ref, False
    else:
        started = monotonic()
        repo, effective_ref = clones.enter_context(
            _load_repo_with_optional_fallback(
                repo_client, repository, ref, cast("str", config.default_branch), fallback
            )
        )
        clone = WorkerClone(repo=repo, seconds=monotonic() - started)
        current_ref, head_detached = get_repo_ref(repo), repo.head.is_detached
    return RepoHandle(
        repo_id=repo_id,
        client=repo_client,
        repository=repository,
        clone=clone,
        config=config,
        ref=effective_ref,
        current_ref=current_ref,
        head_detached=head_detached,
    )


def _clone_extra_handle(
    clones: ExitStack, repo_client: RepoClient, extra: ExtraRepo, *, offline: bool, fallback: bool, defer: bool
) -> RepoHandle:
    """Resolve and clone one of the run's extra repositories, for as long as ``clones`` stays open."""
    repository = repo_client.get_repository(extra.repo_id)
    config = RepositoryConfig.get_config(
        repo_id=extra.repo_id, repository=repository, offline=offline, repo_client=repo_client
    )
    ref = extra.ref or cast("str", config.default_branch)
    return _clone_handle(clones, repo_client, extra.repo_id, repository, config, ref, fallback=fallback, defer=defer)


def _credential_source(repo_client: RepoClient, repositories: Sequence[Repository]) -> CredentialSource:
    """Mint each repository's git egress credential, main first, on each call: a turn can outlive the tokens minted
    at its start. A repository without one keeps its ``None`` slot, since position tells the main credential apart."""

    async def mint(*, keep_going: bool = False) -> list[GitEgressCredential | None]:
        credentials: list[GitEgressCredential | None] = []
        for repository in repositories:
            try:
                credentials.append(await sync_to_async(repo_client.get_git_egress_credential)(repository))
            except Exception:
                if not keep_going:
                    raise
                logger.exception("Could not mint the git egress credential of %s", repository.slug)
                credentials.append(None)
        return credentials

    return mint


@asynccontextmanager
async def set_runtime_ctx(
    repo_id: str,
    *,
    scope: Scope,
    ref: str | None = None,
    issue: Issue | None = None,
    merge_request: MergeRequest | None = None,
    offline: bool = False,
    sandbox_spec: SandboxSpec,
    acting_user_id: int | None = None,
    references: Sequence[ExternalRef] | None = None,
    fallback_ref_on_missing: bool = False,
    repo_client: RepoClient | None = None,
    extra_repos: Sequence[ExtraRepo] = (),
    defer_clone: bool = False,
) -> AsyncGenerator[RuntimeCtx]:
    """Set the runtime context and load repository files to a temporary directory.

    Args:
        repo_id: The repository identifier
        scope: The scope of the context.
        ref: The reference branch or tag. If None, the default branch will be used.
        issue: The issue object if the context is scoped to an issue.
        merge_request: The merge request object if the context is scoped to a merge request.
        offline: Whether to use the cached configuration or to fetch it from the repository.
        sandbox_spec: The run's sandbox (:func:`sandbox_envs.services.build_sandbox_spec`).
        acting_user_id: DAIV user id that triggered the run.
        references: Caller-declared external references, from ``Session.external_refs``.
        fallback_ref_on_missing: When True, a clone that fails because ``ref`` no longer exists on
            the remote (a merged-and-deleted branch) retries on the repository default branch
            instead of raising. ``ctx.repo.ref`` then reflects the branch actually used.
        repo_client: The run's platform client (``ctx.repo.client``); the configured platform's when omitted.
        extra_repos: Repositories cloned in parallel beside the main one, in order; a missing ref falls back alike.
        defer_clone: With a sandbox, clone a repository whose ref is a branch the platform confirms only when a fresh
            container is seeded from it (see :class:`WorkerClone`). For a run that may reuse a warm container: any other
            run seeds one, so the check would only add to its clone.

    Yields:
        RuntimeCtx: The runtime context
    """
    if repo_client is None:
        repo_client = RepoClient.create_instance()
    repository = repo_client.get_repository(repo_id)
    config = RepositoryConfig.get_config(
        repo_id=repo_id, repository=repository, offline=offline, repo_client=repo_client
    )

    if ref is None:
        ref = cast("str", config.default_branch)

    # One client (one httpx pool) per run, carried on the context; httpx connects lazily, so opening it before the
    # clone is free.
    sandbox_client: DAIVSandboxClient | None = None
    if sandbox_spec.enabled:
        sandbox_client = DAIVSandboxClient()
        await sandbox_client.open()

    try:
        with ExitStack() as clones:
            defer = defer_clone and sandbox_client is not None
            clone_main = partial(
                _clone_handle,
                clones,
                repo_client,
                repo_id,
                repository,
                config,
                ref,
                fallback=fallback_ref_on_missing,
                defer=defer,
            )
            clone_extra = partial(
                _clone_extra_handle, clones, repo_client, offline=offline, fallback=fallback_ref_on_missing, defer=defer
            )
            handles = await in_threads(clone_main, *(partial(clone_extra, extra) for extra in extra_repos))
            ctx = RuntimeCtx(
                bot_username=repo_client.current_user.username,
                repos=tuple(handles),
                sandbox=sandbox_spec,
                sandbox_client=sandbox_client,
                credential_source=(
                    _credential_source(repo_client, [h.repository for h in handles])
                    if sandbox_client is not None
                    else None
                ),
                scope=scope,
                issue=issue,
                merge_request=merge_request,
                references=assemble_run_references(
                    references, scope=scope, issue=issue, git_platform=repo_client.git_platform
                ),
                acting_user_id=acting_user_id,
            )
            token = runtime_ctx.set(ctx)
            try:
                yield ctx
            finally:
                runtime_ctx.reset(token)
    finally:
        if sandbox_client is not None:
            try:
                await sandbox_client.close()
            except Exception:
                # A close failure must not mask whatever the run was already raising.
                logger.exception("Failed to close run-scoped sandbox client")


def get_runtime_ctx() -> RuntimeCtx:
    """
    Get the runtime context.

    Raises:
        RuntimeError: If the runtime context is not set.
    """
    ctx = runtime_ctx.get()
    if ctx is None:
        raise RuntimeError(
            "Runtime context not set. "
            "It needs to be set as early as possible on the request lifecycle or task execution. "
            "Use the `automation.agent.context.set_runtime_ctx` context manager to set the context."
        )
    return ctx
