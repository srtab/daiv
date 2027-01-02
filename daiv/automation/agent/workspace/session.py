"""A run's hold on its sandbox container, from the start or warm reuse to the stop or removal.

The run executor builds one ``SandboxSession`` per sandbox-enabled run, acquires it (``acquire_sandbox``) before it
builds the agent (unless the turn skips the sandbox, see ``skips_sandbox``), and releases it once the agent is done,
however it ended. ``SandboxMiddleware.abefore_agent`` records it in the thread's checkpoint, and everything that reaches
the container goes through it: the ``/workspace`` file backend, the ``bash`` tool, git, the publisher and draft
recovery. Subagents share their parent's session.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import io
import logging
import tarfile
from dataclasses import replace
from enum import StrEnum
from itertools import zip_longest
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any, NamedTuple

import httpx
from skills.bundle import SkillBundle
from skills.constants import SKILLS_PATH

from automation.agent.constants import LARGE_TOOL_RESULTS_PATH, TMP_PATH, WORKSPACE_PATH
from automation.agent.context import in_threads, wait_out
from automation.agent.hooks.command import HOOK_DATA_PATH
from automation.agent.setup_progress import SetupProgress, SetupStep, StepState
from core.sandbox.capabilities import SandboxCapabilityProbe
from core.sandbox.egress import is_platform_secret_name, with_platform_credentials
from core.sandbox.registries import PackageRegistries
from core.sandbox.schemas import FsWriteRequest, RunCommandsRequest, StartSessionRequest

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Collection, Mapping

    from sandbox_envs.spec import SandboxSpec

    from automation.agent.context import CredentialSource, RuntimeCtx
    from codebase.base import Repository
    from codebase.clients.base import GitEgressCredential
    from core.sandbox.client import DAIVSandboxClient
    from core.sandbox.schemas import EgressConfigRequest, EgressSecret

logger = logging.getLogger("daiv.tools")

# Couples to the detail of daiv-sandbox's POST /session/ 400 ("egress requires the egress proxy, which is not
# configured on this deployment"): the sandbox exposes no machine-readable code for it.
_EGRESS_PROXY_UNAVAILABLE_MARKER = "egress proxy"
# The same for a session that asks for Docker where no node runs engines ("docker requires a …").
_DOCKER_UNAVAILABLE_MARKER = "docker requires"
# What a start whose Docker engine fails answers; nothing in the answer names the engine.
_START_FAILURE_STATUS = frozenset({500, 503})
_DOCKER_UNSUPPORTED = (
    "the sandbox service does not support it. Configure a Docker engine runtime (DAIV_SANDBOX_ENGINE_RUNTIME) on the "
    "sandbox deployment."
)

_SKILL_PARTS_PATH = f"{WORKSPACE_PATH}/.skills"


def clear_path_command(path: str) -> str:
    """Delete ``path``, which an agent's commands may have locked or turned into a link; a link is never followed."""
    return f"{{ [ -L {path} ] || [ ! -d {path} ] || chmod -R u+rwX {path}; rm -rf {path}; }}"


_CLEAR_SKILLS_COMMAND = (
    f"{clear_path_command(SKILLS_PATH)} && {clear_path_command(_SKILL_PARTS_PATH)} && mkdir -p {SKILLS_PATH}"
)

_CLEAR_PERSONAL_FILES_COMMAND = (
    f"{clear_path_command(LARGE_TOOL_RESULTS_PATH)} && {clear_path_command(HOOK_DATA_PATH)} && "
    f"{clear_path_command(TMP_PATH)} && mkdir -p {TMP_PATH}"
)


class SandboxEgressUnavailableError(RuntimeError):
    """Raised when a session's resolved egress policy cannot be provisioned because the sandbox has
    no egress proxy configured (no shared egress CA). daiv-sandbox rejects such a session up front
    with HTTP 400 and a detail naming the egress proxy (see its ``POST /session/`` handler).
    Fail-closed: an environment that requires a restricted egress policy must not run without that
    policy in force."""


class SandboxAcquisition(StrEnum):
    """How a run got its container."""

    WARM = "warm"
    """The thread's warm container, reused."""
    NEW = "new"
    """A fresh container: the checkpoint named none (the thread's first sandbox turn, or a one-shot run)."""
    GONE = "gone"
    """A fresh container: the one the checkpoint named no longer exists, or could not be confirmed."""
    ENV_CHANGED = "env_changed"
    """A fresh container: the warm one was started from another spec, or holds other submodules."""
    EGRESS_FAILED = "egress_failed"
    """A fresh container: the run's egress could not be pushed onto the warm one."""
    SKILLS_FAILED = "skills_failed"
    """A fresh container: the run's skills could not be placed in the warm one, or another person's taken out of it."""
    PLUGIN_GONE = "plugin_gone"
    """A fresh container: hooks of a plugin this run doesn't have may have changed the warm one."""
    NOT_ACQUIRED = "not_acquired"
    """No container: the run ended before ``acquire`` succeeded."""


class SessionSeed(NamedTuple):
    """What a freshly started container is seeded with."""

    repo_archive: bytes
    repos_archive: bytes | None = None


class SandboxSession:
    """One run's hold on a sandbox container.

    ``acquire`` reuses the thread's warm container when it still exists and was started from the same spec (a
    checkpoint with no recorded fingerprint counts as the same, unless the spec asks for Docker), and otherwise starts
    and seeds a fresh one. Either way the container runs with the egress this run provisions, when it provisions any:
    the environment's policy plus the git-platform rules and a freshly minted token per repository, and with the run's
    skills in ``/workspace/skills`` in place of whatever was there. A container that another person's run used loses the
    scratchpad and the saved long results, and one where a plugin's hooks may have run is only reused by runs that have
    the plugin. ``refresh_credential`` re-mints them before a publish.
    ``release`` stops the container so the thread's next turn can reuse it, or removes it for a one-shot run and for a
    container no checkpoint names, which no later turn could find.

    A spec that asks for Docker where the sandbox service has none, or can't start its engine, runs without it:
    ``acquire`` turns ``spec.docker`` off, so ``spec`` and ``fingerprint`` say what the held container has, and a later
    turn gets a container with Docker once the service can give it one.

    Args:
        client: The run's sandbox transport, opened by ``set_runtime_ctx``; the session never opens or closes it.
        spec: The run's sandbox spec; its fingerprint tells a warm container started from another spec.
        credential_source: Mints every repository's git egress credential, main first; ``None`` provisions the spec's
            egress alone.
        fetched_submodules: ``RuntimeCtx.fetched_submodules``; a warm container that holds another set is replaced.
        progress: The run's setup steps, which ``acquire`` reports to.
    """

    def __init__(
        self,
        client: DAIVSandboxClient,
        spec: SandboxSpec,
        *,
        credential_source: CredentialSource | None = None,
        fetched_submodules: tuple[str, ...] = (),
        progress: SetupProgress | None = None,
    ) -> None:
        if not spec.enabled:
            raise ValueError("A sandbox session needs a spec with a base image")
        self._client = client
        self._spec = spec
        self._credential_source = credential_source
        self._fetched_submodules = fetched_submodules
        self._progress = progress or SetupProgress()
        self._session_id: str | None = None
        self._egress: EgressConfigRequest | None = None
        self._credentials: list[GitEgressCredential | None] = []
        self._acquisition = SandboxAcquisition.NOT_ACQUIRED
        self._checkpointed = False
        self._person: str | None = None
        self._hook_plugins: frozenset[int] = frozenset()
        self._skills = SkillBundle()
        self._cleanups: set[asyncio.Task[None]] = set()
        self._added_slots: dict[str, int] = {}

    @property
    def client(self) -> DAIVSandboxClient:
        return self._client

    @property
    def spec(self) -> SandboxSpec:
        return self._spec

    @property
    def progress(self) -> SetupProgress:
        return self._progress

    @property
    def session_id(self) -> str | None:
        """The held container's id: ``None`` before ``acquire`` and after ``release``."""
        return self._session_id

    @property
    def is_acquired(self) -> bool:
        return self._session_id is not None

    @property
    def acquisition(self) -> SandboxAcquisition:
        """How ``acquire`` got the container: ``NOT_ACQUIRED`` until an ``acquire`` succeeds, kept after ``release``."""
        return self._acquisition

    @property
    def skills(self) -> SkillBundle:
        """What the last ``acquire`` placed in ``/workspace/skills``; empty before it."""
        return self._skills

    @property
    def person(self) -> str | None:
        """Whom the run of the last ``acquire`` acts for, recorded beside the container's id so a later turn can tell
        another person's container; ``None`` before it."""
        return self._person

    @property
    def hook_plugins(self) -> frozenset[int]:
        """The ids of the plugins whose hooks may have run in the held container before this run."""
        return self._hook_plugins

    @property
    def fingerprint(self) -> str:
        """The run's spec fingerprint, recorded beside the container's id so a later turn can tell a changed spec, and
        folded with the submodules the run fetched, so a run never inherits one its person couldn't fetch."""
        if not self._fetched_submodules:
            return self._spec.fingerprint
        return hashlib.sha256("\n".join((self._spec.fingerprint, *self._fetched_submodules)).encode()).hexdigest()

    def mark_checkpointed(self) -> None:
        """Note that the thread's checkpoint now names the held container, so ``release`` may keep it for reuse."""
        self._checkpointed = True

    async def acquire(
        self,
        *,
        prior_id: str | None,
        prior_fingerprint: str | None,
        seed: Callable[[], Awaitable[SessionSeed]],
        skills: SkillBundle | None = None,
        prior_person: str | None = None,
        person_id: int | None = None,
        prior_hook_plugins: Collection[int] = (),
        plugin_ids: Collection[int | None] = (),
    ) -> None:
        """Hold a container for this run, which acts for ``person_id``, ``None`` for nobody.

        ``prior_id``, ``prior_fingerprint``, ``prior_person`` and ``prior_hook_plugins`` are what the thread's
        checkpoint recorded, and ``plugin_ids`` the plugins of this run. ``seed`` builds the repository archives, and
        runs only when no warm container is reused, before one is started: a failed build (a clone, say) leaves no
        container behind. ``skills`` is what the run may load, nothing when omitted.
        Raises ``SandboxEgressUnavailableError`` when the sandbox has no egress proxy for an environment that needs one,
        and re-raises a failed build or start, or a failed seed after removing the new container. A reuse that fails or
        is cancelled stops the warm container, and a start cancelled in flight removes the container the sandbox still
        creates, before the error propagates.
        """
        if self._session_id is not None:
            raise RuntimeError(f"Sandbox session {self._session_id} is already acquired")
        self._checkpointed = False
        self._person = "nobody" if person_id is None else str(person_id)
        self._hook_plugins = frozenset()
        self._skills = SkillBundle() if skills is None else skills
        wants_docker = self._spec.docker
        await self._resolve_docker(prior_fingerprint)
        egress = await self._provision_egress()
        acquisition = SandboxAcquisition.NEW
        if prior_id is not None:
            try:
                async with self._progress.step(SetupStep.WAKE):
                    if set(prior_hook_plugins) <= set(plugin_ids):
                        acquisition = await self._reuse(prior_id, prior_fingerprint, prior_person, egress)
                    else:
                        acquisition = await self._replace_for_plugins(prior_id)
                    if acquisition is not SandboxAcquisition.WARM:
                        await self._progress.finish(SetupStep.WAKE, StepState.SKIPPED, reason=acquisition.value)
            except BaseException:
                # Not held yet, so ``release`` would leave running the container the probe may have restarted.
                await self._finish(self._close(prior_id, force=False, after="a failed or cancelled reuse"))
                raise
            if acquisition is SandboxAcquisition.WARM:
                self._session_id, self._egress, self._acquisition = prior_id, egress, acquisition
                self._hook_plugins = frozenset(prior_hook_plugins)
                self._checkpointed = True
                return
            await self._resolve_docker()
            await self._progress.drop(SetupStep.UPDATE)
        archives = await seed()
        async with self._progress.step(SetupStep.START):
            session_id = await self._start(egress)
            if wants_docker and not self._spec.docker:
                await self._progress.finish(SetupStep.START, StepState.GAP)
        async with self._progress.step(SetupStep.COPY):
            await self._seed(session_id, archives)
        self._session_id, self._egress, self._acquisition = session_id, egress, acquisition

    async def refresh_credential(self) -> bool:
        """Re-mint every repository's git-platform token and push them onto the held container; return whether any
        changed.

        Nothing is minted when the container carries no platform token (no egress proxy, or a token-less start), and
        nothing is pushed when the re-mint yields no token or the same ones: GitLab's clone tokens are day-cached, so in
        practice only GitHub's per-call installation tokens rotate. Each skip is debug-logged. A repository whose
        re-mint fails or yields no token keeps the token it holds, so one repository can't hold back the others'
        refresh. Raises on a failed push.
        """
        session_id = self._session_id
        if session_id is None:
            raise RuntimeError("Refreshing the egress credential needs an acquired sandbox session")
        current = self._egress
        incumbent = _platform_secrets(current)
        if current is None or not incumbent or self._credential_source is None:
            logger.debug(
                "Not refreshing platform egress for sandbox session %s: it carries no platform token", session_id
            )
            return False
        minted = await self._credential_source(keep_going=True)
        credentials = [
            new if new is not None and new.value is not None else held
            for new, held in zip_longest(minted, self._credentials)
        ]
        egress = with_platform_credentials(current, credentials)
        fresh = _platform_secrets(egress)
        if not fresh:
            logger.debug(
                "Not refreshing platform egress for sandbox session %s: no token could be resolved", session_id
            )
            return False
        if fresh == incumbent:
            logger.debug(
                "Not refreshing platform egress for sandbox session %s: the re-mint returned the incumbent tokens",
                session_id,
            )
            return False
        await self._client.update_egress(session_id, egress)
        self._egress, self._credentials = egress, credentials
        return True

    async def aadd_repository(
        self, repository: Repository, mint: Callable[[], Awaitable[GitEgressCredential | None]]
    ) -> None:
        """Give the held container a git egress credential for ``repository``, a submodule about to publish, and push
        it now: the rule is new, so no refresh window applies.

        It takes a slot after the acquire-time ones, whose secret indices stay put; a second call for the same
        repository mints anew into the same slot. A later turn's acquire mints the acquire-time list alone, so the
        credential leaves the container until that repository's next publish. Raises on a failed mint or push.
        """
        session_id = self._session_id
        if session_id is None:
            raise RuntimeError("Adding a repository's egress credential needs an acquired sandbox session")
        credential = await mint()
        credentials = list(self._credentials)
        slot = self._added_slots.get(repository.slug)
        if slot is None or slot >= len(credentials):
            slot = len(credentials)
            credentials.append(credential)
        else:
            credentials[slot] = credential
        egress = with_platform_credentials(self._egress, credentials)
        await self._client.update_egress(session_id, egress)
        self._added_slots[repository.slug] = slot
        self._egress, self._credentials = egress, credentials

    async def release(self, *, resumable: bool) -> None:
        """Stop the container, keeping it for the thread's next turn (``resumable``), or remove it. A container the
        checkpoint does not name yet (the run failed before ``SandboxMiddleware`` recorded it) is removed either way.

        Idempotent, and a failed close is logged, not raised. It also finishes any cleanup ``acquire`` started that a
        repeated chat Stop abandoned. A repeated Stop does not cut either short: the cancellation is re-raised after.
        """
        session_id, self._session_id, self._egress = self._session_id, None, None
        if session_id is not None:
            keep = resumable and self._checkpointed
            self._track(self._close(session_id, force=not keep, after="the run"))
        await wait_out(self._cleanups)

    def _track(self, cleanup: Awaitable[None]) -> asyncio.Task[None]:
        task = asyncio.ensure_future(cleanup)
        self._cleanups.add(task)
        task.add_done_callback(self._cleanups.discard)
        return task

    async def _finish(self, cleanup: Awaitable[None]) -> None:
        await wait_out({self._track(cleanup)})

    async def _close(self, session_id: str, *, force: bool, after: str) -> None:
        """Stop ``session_id``, or remove it with ``force``; a failure is logged as a possible leak, never raised.

        A 409 is a failure too: the sandbox's per-session lock was busy, so the container was never closed.
        """
        try:
            await self._client.close_session(session_id, force=force)
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code == 404:
                logger.debug("Sandbox session %s already gone", session_id)
            else:
                logger.exception(
                    "Failed to close sandbox session %s after %s (status=%s); the container may have leaked",
                    session_id,
                    after,
                    exc.response.status_code,
                )
        except Exception:
            logger.exception(
                "Failed to close sandbox session %s after %s; the container may have leaked", session_id, after
            )

    async def _resolve_docker(self, prior_fingerprint: str | None = None) -> None:
        """Turn ``spec.docker`` off when the service says it has no Docker, for a warm container started with Docker
        too: the service no longer starts its engine. Without an answer only such a container, which
        ``prior_fingerprint`` tells, keeps it, because a service older than Docker ignores the request for it instead of
        refusing."""
        if not self._spec.docker:
            return
        status = await SandboxCapabilityProbe().aget(self._client)
        if status is None:
            if prior_fingerprint != self.fingerprint:
                self._drop_docker("the sandbox service could not be asked whether it supports it")
        elif not status.docker:
            self._drop_docker(_DOCKER_UNSUPPORTED)

    def _drop_docker(self, reason: str) -> None:
        logger.error("The sandbox environment turns Docker on, but the run gets no Docker: %s", reason)
        self._spec = replace(self._spec, docker=False)

    async def _provision_egress(self) -> EgressConfigRequest | None:
        """The spec's egress plus the package registries' rules, when the environment allows them, and the git-platform
        rules.

        DAIV pushes from inside the sandbox, so a network-off environment is still opened to the git host when the run
        holds a push token. Without one (evals' token-less platform) it stays isolated: there is nothing to push, and
        opening it would force the egress proxy onto hermetic runs.
        """
        credentials = await self._credential_source() if self._credential_source is not None else []
        self._credentials = credentials
        egress = self._spec.egress
        if egress is not None and self._spec.package_registries:
            status = await SandboxCapabilityProbe().aget(self._client)
            egress = PackageRegistries.allow_in(egress, by_path=status is not None and status.enforces_path_prefix)
        if not any(credentials) or (egress is None and all(c is None or c.value is None for c in credentials)):
            return egress
        return with_platform_credentials(egress, credentials)

    async def _reuse(
        self, prior_id: str, prior_fingerprint: str | None, prior_person: str | None, egress: EgressConfigRequest | None
    ) -> SandboxAcquisition:
        """Ready the thread's warm container for this run; return ``WARM`` when it may be reused, else the reason it
        may not (``ENV_CHANGED``, ``GONE``, ``EGRESS_FAILED`` or ``SKILLS_FAILED``).

        One started from another spec is removed without being woken first; one that could not be readied is
        removed too. A checkpoint without a fingerprint predates Docker, so its container never has an engine.
        """
        if prior_fingerprint != self.fingerprint and (prior_fingerprint is not None or self._spec.docker):
            logger.info(
                "Sandbox environment or fetched submodules changed since session %s started; replacing it", prior_id
            )
            await self._close(prior_id, force=True, after="an environment change")
            return SandboxAcquisition.ENV_CHANGED
        if not await self._exists(prior_id):
            return SandboxAcquisition.GONE
        if not await self._push_egress(prior_id, egress):
            await self._close(prior_id, force=True, after="egress refresh failure")
            return SandboxAcquisition.EGRESS_FAILED
        try:
            if prior_person != self._person:
                await self._run(prior_id, _CLEAR_PERSONAL_FILES_COMMAND)
            await self._place_skills(prior_id)
        except Exception:
            logger.warning(
                "Could not clear and refill warm sandbox session %s; recreating the session instead",
                prior_id,
                exc_info=True,
            )
            await self._close(prior_id, force=True, after="a failure to place the run's skills")
            return SandboxAcquisition.SKILLS_FAILED
        logger.info("Reusing warm sandbox session %s", prior_id)
        return SandboxAcquisition.WARM

    async def _replace_for_plugins(self, prior_id: str) -> SandboxAcquisition:
        logger.info("This run lacks a plugin whose hooks may have run in session %s; replacing it", prior_id)
        await self._close(prior_id, force=True, after="a change of plugins")
        return SandboxAcquisition.PLUGIN_GONE

    async def _exists(self, session_id: str) -> bool:
        """Whether ``session_id`` still exists on the sandbox, restarting it if stopped.

        ``session_exists`` maps a 404 (container gone) to ``False``, so an error here means the session could not be
        confirmed, not that it is gone. That soft-fails to ``False``, so a flaky check starts a fresh container instead
        of failing the run; the prior one may still be alive, so it is logged as possibly leaked.
        """
        try:
            return await self._client.session_exists(session_id)
        except httpx.HTTPError:
            logger.exception(
                "Could not validate sandbox session %s for reuse; creating a fresh session. The prior "
                "container may have leaked and will be reclaimed by the sandbox reaper.",
                session_id,
            )
            return False

    async def _push_egress(self, session_id: str, egress: EgressConfigRequest | None) -> bool:
        """Push this run's egress onto a warm container before reusing it; return whether it may be reused.

        The container's proxy still injects the token an earlier run gave it, which may have expired since. ``None`` (a
        token-less or network-off run) has nothing to push. A failed push (a sandbox too old for the route → 404, a
        container without the egress proxy → 409, a transport error) returns ``False``, so the caller starts a fresh
        container, whose start carries a valid token. Only ``httpx`` errors degrade that way.
        """
        if egress is None:
            return True
        try:
            await self._client.update_egress(session_id, egress)
        except httpx.HTTPError:
            logger.warning(
                "Egress refresh failed for warm sandbox session %s; recreating the session instead",
                session_id,
                exc_info=True,
            )
            return False
        return True

    async def _start(self, egress: EgressConfigRequest | None) -> str:
        """Start a container, once more without Docker when Docker is what the service could not give it."""
        try:
            return await self._start_container(egress)
        except httpx.HTTPStatusError as exc:
            reason = self._docker_failure(exc) if self._spec.docker else None
            if reason is None:
                raise
        self._drop_docker(reason)
        return await self._start_container(egress)

    @staticmethod
    def _docker_failure(exc: httpx.HTTPStatusError) -> str | None:
        """Why a start that asked for Docker may work without it; ``None`` for a failure of something else."""
        status = exc.response.status_code
        if status == 400 and _DOCKER_UNAVAILABLE_MARKER in exc.response.text.lower():
            return _DOCKER_UNSUPPORTED
        if status in _START_FAILURE_STATUS:
            return (
                f"the sandbox service could not start the session with it ({status}), so DAIV tries again without it. "
                "Check that the service can pull and start its Docker engine image."
            )
        return None

    async def _start_container(self, egress: EgressConfigRequest | None) -> str:
        spec = self._spec
        start = asyncio.ensure_future(
            self._client.start_session(
                StartSessionRequest(
                    base_image=spec.base_image,
                    egress=egress,
                    memory_bytes=spec.memory_bytes,
                    cpus=spec.cpus,
                    environment=spec.env_vars or None,
                    docker=spec.docker,
                )
            )
        )
        try:
            return await asyncio.shield(start)
        except asyncio.CancelledError:
            await self._finish(self._remove_once_started(start))
            raise
        except httpx.HTTPStatusError as exc:
            detail = (exc.response.text or "").lower()
            if exc.response.status_code == 400 and _EGRESS_PROXY_UNAVAILABLE_MARKER in detail:
                logger.error(
                    "Sandbox rejected egress-required session (400): the egress proxy/CA is not configured "
                    "on the sandbox deployment. Aborting run (fail-closed)."
                )
                raise SandboxEgressUnavailableError(
                    "The resolved sandbox environment requires the egress proxy, but the sandbox rejected "
                    "the session (400). Configure the shared egress CA (DAIV_SANDBOX_EGRESS_CA_CERT_FILE + "
                    "DAIV_SANDBOX_EGRESS_CA_KEY_FILE) on the sandbox deployment to enable the egress proxy."
                ) from exc
            raise

    async def _remove_once_started(self, start: asyncio.Future[str]) -> None:
        """Remove the container a cancelled start still creates: the sandbox finishes the start, and only this run
        could learn the container's id. A start that got no answer may have created one this run cannot name."""
        try:
            session_id = await start
        except httpx.HTTPStatusError, httpx.ConnectError:
            return
        except Exception:
            logger.exception("Sandbox start for a cancelled run got no answer; the container may have leaked")
            return
        await self._close(session_id, force=True, after="a cancelled start")

    async def _seed(self, session_id: str, archives: SessionSeed) -> None:
        try:
            await self._client.seed_session(
                session_id, repo_archive=archives.repo_archive, repos_archive=archives.repos_archive
            )
            await self._place_skills(session_id)
        # BaseException: a stopped turn must not leave the new container behind.
        except BaseException as exc:
            if isinstance(exc, Exception):
                logger.exception("Failed to seed sandbox session %s", session_id)
            await self._finish(self._close(session_id, force=True, after="an interrupted seed"))
            raise

    async def _place_skills(self, session_id: str) -> None:
        """Make ``/workspace/skills`` hold the run's skills and nothing else."""
        await self._run(session_id, _CLEAR_SKILLS_COMMAND)
        parts = self._skills.parts()

        def pack() -> bytes | None:
            return next(parts, None)

        number = 0
        while (part := await asyncio.to_thread(pack)) is not None:
            path = f"{_SKILL_PARTS_PATH}/{number}.tar.gz"
            # ``content`` is what the wire carries, so ``Base64Bytes`` takes it encoded.
            response = await self._client.fs_write(
                session_id, FsWriteRequest(path=path, content=base64.b64encode(part))
            )
            if response.error is not None:
                raise RuntimeError(f"Uploading {path} failed: {response.error}")
            await self._run(session_id, f"gzip -dc {path} | tar -xmf - -C {SKILLS_PATH} && rm -f {path}")
            number += 1

    async def _run(self, session_id: str, command: str) -> None:
        # No per-command limit: the request's own timeout still bounds the call.
        response = await self._client.run_commands(session_id, RunCommandsRequest(commands=[command], timeout=0))
        (result,) = response.results
        if result.exit_code != 0:
            raise RuntimeError(f"Preparing the sandbox's files failed (exit {result.exit_code}): {result.output}")


def _make_repo_archive(working_dir: str) -> bytes:
    """Tar the contents of `working_dir` (members are relative to working_dir), without git-lfs's object store and
    the git hooks."""
    repo_dir = Path(working_dir)
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for child in repo_dir.iterdir():
            tf.add(child, arcname=child.name, filter=_without_lfs_store_or_hooks(repo_dir))
    return buf.getvalue()


def _without_lfs_store_or_hooks(
    root: Path, arc_prefix: str = ""
) -> Callable[[tarfile.TarInfo], tarfile.TarInfo | None]:
    """A tar filter that leaves out the ``lfs`` and ``hooks`` directories directly inside every git directory
    (``.git/lfs``, ``.git/modules/**/hooks``): git-lfs's object store, whose content the checked-out files already
    hold, and the hooks a worker's system-wide LFS filter installs, which fail in a sandbox that has no git-lfs."""

    def keep(info: tarfile.TarInfo) -> tarfile.TarInfo | None:
        path = PurePosixPath(info.name.removeprefix(arc_prefix))
        if info.isdir() and path.name in ("lfs", "hooks") and ".git" in path.parts and _is_git_dir(root / path.parent):
            return None
        return info

    return keep


def _is_git_dir(path: Path) -> bool:
    return (path / "HEAD").is_file() and (path / "objects").is_dir()


def _make_repos_archive(extra_dirs: Mapping[str, str]) -> bytes | None:
    """Tar each extra repository's contents under ``<slug>/``, with a directory entry for every slug component;
    ``None`` without any."""
    if not extra_dirs:
        return None
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        added: set[str] = set()
        for slug, working_dir in extra_dirs.items():
            parts = slug.split("/")
            for depth in range(1, len(parts) + 1):
                name = "/".join(parts[:depth])
                if name not in added:
                    added.add(name)
                    info = tarfile.TarInfo(name)
                    info.type, info.mode = tarfile.DIRTYPE, 0o755
                    tf.addfile(info)
            for child in Path(working_dir).iterdir():
                tf.add(
                    child,
                    arcname=f"{slug}/{child.name}",
                    filter=_without_lfs_store_or_hooks(Path(working_dir), f"{slug}/"),
                )
    return buf.getvalue()


def _platform_secrets(egress: EgressConfigRequest | None) -> dict[str, EgressSecret]:
    if egress is None:
        return {}
    return {name: secret for name, secret in egress.secrets.items() if is_platform_secret_name(name)}


async def _seed_archives(working_dir: str, extra_dirs: Mapping[str, str] | None = None) -> SessionSeed:
    """The repository and extra-repositories archives a fresh sandbox session is seeded with."""
    repo_archive, repos_archive = await asyncio.gather(
        asyncio.to_thread(_make_repo_archive, working_dir), asyncio.to_thread(_make_repos_archive, extra_dirs or {})
    )
    return SessionSeed(repo_archive, repos_archive)


async def acquire_sandbox(session: SandboxSession, ctx: RuntimeCtx, checkpointed: Mapping[str, Any]) -> RuntimeCtx:
    """Acquire the run's container, reusing the warm one ``checkpointed`` (the thread's last checkpoint values) names
    when ``SandboxSession.acquire`` can, else starting one seeded from the worker's clones, taken then if deferred,
    once the LFS content their checkouts deferred is downloaded. Either way it holds ``ctx.skills``. Returns ``ctx``, or
    for a seeded container ``ctx`` with that download's reports."""
    acquired = ctx

    async def seed() -> SessionSeed:
        nonlocal acquired
        clone = SetupProgress.clone_of((handle.repo_id for handle in ctx.repos), ctx.repo.ref)
        await session.progress.plan({
            SetupStep.CLONE: clone,
            SetupStep.START: {"env": session.spec.name},
            SetupStep.COPY: {},
        })
        async with session.progress.step(SetupStep.CLONE):
            await in_threads(
                lambda: ctx.gitrepo, *((lambda handle=handle: handle.gitrepo) for handle in ctx.extra_repos)
            )
            acquired = await ctx.adownload_deferred_lfs()
            return await _seed_archives(
                str(acquired.gitrepo.working_dir),
                {h.repository.slug: str(h.gitrepo.working_dir) for h in acquired.extra_repos},
            )

    await session.acquire(
        prior_id=checkpointed.get("session_id"),
        prior_fingerprint=checkpointed.get("sandbox_fingerprint"),
        seed=seed,
        skills=SkillBundle(ctx.skills),
        prior_person=checkpointed.get("sandbox_person"),
        person_id=ctx.acting_user_id,
        prior_hook_plugins=checkpointed.get("sandbox_hook_plugins") or (),
        plugin_ids=[plugin.plugin_id for plugin in ctx.plugins],
    )
    return acquired
