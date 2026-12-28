from __future__ import annotations

import asyncio
import logging
import uuid
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from django.db import IntegrityError, transaction
from django.db.models import Q
from django.utils import timezone

from asgiref.sync import async_to_sync, sync_to_async

from automation.agent import validators
from automation.agent.references import MAX_REFS_PER_SUBMISSION, merge_stored_refs
from sessions.admission import aassert_repo_access
from sessions.live.notify import asession_changed
from sessions.models import (
    LINK_FAILED_PREFIX,
    EventKind,
    EventState,
    InboxEvent,
    MergeRequestOwnership,
    Run,
    RunStatus,
    Session,
    SessionOrigin,
)
from sessions.queue import ENQUEUE_FAILED_PREFIX, aenqueue_run, amark_failed_and_advance
from sessions.repo_state import mr_to_payload
from sessions.tasks import generate_batch_title_task
from sessions.validators import MAX_REPOS_PER_BATCH

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Sequence
    from datetime import datetime

    from accounts.models import User
    from automation.agent.references import RefIn
    from codebase.base import MergeRequest
    from schedules.models import ScheduledJob

logger = logging.getLogger("daiv.sessions")


@dataclass(frozen=True)
class RepoTarget:
    """``references`` add to the batch's for this repository; ``waits_for_run_id`` holds its run QUEUED until that
    run has finished. ``merge_request_iid`` runs the job on that merge request in place of ``ref``."""

    repo_id: str
    ref: str = ""
    sandbox_environment_id: str | None = None
    prompt: str = ""
    references: tuple[RefIn, ...] = ()
    waits_for_run_id: uuid.UUID | None = None
    merge_request_iid: int | None = None


@dataclass(frozen=True)
class BatchSubmitFailure:
    """``task_enqueued``: the run's task reached the queue but could not be linked to its row, so it runs untracked."""

    repo_id: str
    ref: str
    error: str
    task_enqueued: bool = False


@dataclass(frozen=True)
class BatchSubmitResult:
    """``outcomes`` holds one entry per submitted target, in order: its ``Run``, or why it could not start. A ``shared``
    session's single outcome is its main repository's, the first target."""

    batch_id: uuid.UUID
    outcomes: list[Run | BatchSubmitFailure] = field(default_factory=list)
    shared: bool = False

    @property
    def runs(self) -> list[Run]:
        return [outcome for outcome in self.outcomes if not isinstance(outcome, BatchSubmitFailure)]

    @property
    def failed(self) -> list[BatchSubmitFailure]:
        return [outcome for outcome in self.outcomes if isinstance(outcome, BatchSubmitFailure)]

    def started[T](self, targets: Sequence[T]) -> list[tuple[T, Run]]:
        """Each started ``Run`` with the target it was submitted for, ``targets`` being the submitted ones in order."""
        paired = zip(targets[:1] if self.shared else targets, self.outcomes, strict=True)
        return [(target, outcome) for target, outcome in paired if not isinstance(outcome, BatchSubmitFailure)]


def _validate(repos: list[RepoTarget]) -> None:
    if not repos:
        raise ValueError("repos must contain at least one entry")
    if len(repos) > MAX_REPOS_PER_BATCH:
        raise ValueError(f"repos exceeds the maximum of {MAX_REPOS_PER_BATCH}")


def get_or_create_session(
    *,
    thread_id: str,
    origin: str,
    repo_id: str,
    ref: str = "",
    user=None,
    external_username: str = "",
    external_provider: str = "",
    external_uid: str = "",
    title: str = "",
    agent_model: str = "",
    agent_thinking_level: str = "",
    sandbox_environment_id: str | None = None,
    scheduled_job=None,
    merge_request_iid: int | None = None,
    mcp_overrides: dict | None = None,
    plugin_overrides: dict | None = None,
    parent: Session | None = None,
) -> Session:
    """Idempotent session bootstrap keyed on thread_id. First caller sets origin
    and context; later callers just bump last_active_at (a webhook session later
    continued via API keeps origin=issue_webhook). External refs never land here —
    :func:`_amerge_session_refs` writes them only after a run row exists.

    ``parent`` is the coordinator session that delegated this one.
    """
    session, created = Session.objects.get_or_create(
        thread_id=thread_id,
        defaults={
            "origin": origin,
            "repo_id": repo_id,
            "ref": ref,
            "user": user,
            "external_username": external_username,
            "external_provider": external_provider,
            "external_uid": external_uid,
            "title": title[: Session._meta.get_field("title").max_length],  # ty: ignore[missing-union-attribute]
            "agent_model": agent_model,
            "agent_thinking_level": agent_thinking_level,
            "sandbox_environment_id": sandbox_environment_id,
            "scheduled_job": scheduled_job,
            "merge_request_iid": merge_request_iid,
            "mcp_overrides": mcp_overrides or {},
            "plugin_overrides": plugin_overrides or {},
            "parent": parent,
        },
    )
    if not created:
        session.touch()
    return session


async def _amerge_session_refs(session: Session, external_refs: list[dict]) -> None:
    """Merge newly declared refs into the session row under a row lock, re-reading the column
    inside the transaction so concurrent continuations can't clobber each other's refs.
    (SQLite ignores FOR UPDATE; on Postgres the lock is real.)

    Called only after the submission's run row exists — a failed claim leaves no refs behind —
    and before enqueue, so an enqueue failure can still leave them: accepted, since the caller
    is told the submission failed and a resubmit re-declares them.
    """

    def _merge_locked() -> list[dict]:
        with transaction.atomic():
            current = Session.objects.select_for_update().only("external_refs").get(pk=session.pk).external_refs
            merged = merge_stored_refs(current, external_refs)
            if merged != current:
                Session.objects.filter(pk=session.pk).update(external_refs=merged)
            return merged

    session.external_refs = await sync_to_async(_merge_locked)()


class SessionBusyError(Exception):
    """A continuation tried to change its session's MCP overrides while another of its runs is unfinished."""


async def _aset_session_mcp_overrides(session: Session, mcp_overrides: dict, *, run: Run | None = None) -> None:
    """Replace a continued session's MCP overrides under a row lock, before its follow-up is posted or once ``run``'s
    row exists.

    Raises :class:`SessionBusyError` while another run on the session is unfinished: ``run_job_task`` reads the
    overrides when a run starts, so that run would start with these instead of its own.
    """

    def _set_locked() -> None:
        with transaction.atomic():
            current = Session.objects.select_for_update().only("mcp_overrides").get(pk=session.pk).mcp_overrides
            if current == mcp_overrides:
                return
            others = Run.objects.filter(session_id=session.pk).exclude(status__in=RunStatus.terminal())
            if run is not None:
                others = others.exclude(pk=run.pk)
            if others.exists():
                raise SessionBusyError(
                    "mcp_overrides can't change while another run on this thread is unfinished; resubmit once it is"
                )
            Session.objects.filter(pk=session.pk).update(mcp_overrides=mcp_overrides)

    await sync_to_async(_set_locked)()
    session.mcp_overrides = mcp_overrides


async def apersist_session_ref(
    *, thread_id: str, current_ref: str, merge_request: MergeRequest | dict | None, published: bool
) -> None:
    """Sync ``Session.ref`` with the branch the agent is working on.

    ``Session.ref`` is the branch a session is *working on*, not the one it started from —
    that stays on every ``Run.ref``, which nothing rewrites — so the composer pill and the
    session list keep agreeing with the merge request beside them. ``current_ref`` is the branch
    the clone landed on, ``""`` when it landed on a tag or a commit.

    A blank ref is filled only when the branch is known: a merge request that didn't revive stays an
    ``lc:2`` envelope with no top-level ``source_branch``, and a publish can land before its merge
    request opens, so either leaves it alone.

    A merged branch is never written: the merge request can merge while the run works on it, which already moved the
    session off its branch (``sessions.auto_archive``).
    """
    payload = mr_to_payload(merge_request) or {}
    branch, iid = payload.get("working_branch"), payload.get("id")
    session = Session.objects.filter(thread_id=thread_id)
    repo_id = await session.values_list("repo_id", flat=True).afirst() or ""
    is_merged_branch = MergeRequestOwnership.objects.ais_merged_branch
    moved = isinstance(branch, str) and branch not in ("", current_ref)
    keeps_current = branch == current_ref or (not published and (moved or merge_request is None))
    updated = 0
    if moved and not await is_merged_branch(repo_id, branch, merge_request_iid=iid):
        updated = await session.exclude(ref=branch).aupdate(ref=branch)
    elif (
        current_ref
        and keeps_current
        # The iid of the merge request that merged would make ``current_ref`` count as merged too.
        and not await is_merged_branch(repo_id, current_ref, merge_request_iid=None if moved else iid)
    ):
        updated = await session.filter(ref="").aupdate(ref=current_ref)
    if updated:
        await asession_changed(thread_id)


async def aget_session_ref(*, thread_id: str) -> str:
    """The branch a session is working on, or ``""`` when it has none (or no such session).

    The read side of :func:`apersist_session_ref`, for a webhook re-trigger that carries no ref of
    its own — an issue is not a branch.
    """
    return await Session.objects.filter(thread_id=thread_id).values_list("ref", flat=True).afirst() or ""


@dataclass(frozen=True)
class TaskRun:
    """The ``Run`` linked to a task result and the DAIV user it acts as, read when the task starts, so a user who
    linked their platform account meanwhile is the one it acts as."""

    run_id: str | None = None
    user_id: int | None = None


async def aget_task_run(task_result_id: uuid.UUID | str) -> TaskRun:
    """The ``Run`` linked to a task result; an empty :class:`TaskRun` when none is.

    An addressor's Run commits with its task (``sessions.merge_request_runs.starter.RunStarter``), so a worker that
    sees the task sees its Run too.
    """
    run = await Run.objects.filter(task_result_id=task_result_id).only("pk", "user_id", "acts_as_user").afirst()
    if run is None:
        logger.warning("No run is linked to task result %s; running without one", task_result_id)
        return TaskRun()
    return TaskRun(run_id=str(run.pk), user_id=run.acting_user_id)


async def areset_session_ref(*, thread_id: str, new_ref: str) -> None:
    """Re-pin ``Session.ref`` after a run fell back off a vanished branch.

    Unlike :func:`apersist_session_ref` (success-only, driven by the run's outcome), this
    fires the moment the clone falls back, so the session self-heals even if the turn fails.
    """
    if await Session.objects.filter(thread_id=thread_id).exclude(ref=new_ref).aupdate(ref=new_ref):
        await asession_changed(thread_id)


def pinned_agent_override(session: Session) -> tuple[str, str]:
    """The model and thinking level ``session`` pins, for a follow-up run on it; empty when it pins none or its model
    can no longer be used, so the run takes the default."""
    try:
        return validators.validate_agent_override(session.agent_model, session.agent_thinking_level)
    except validators.AgentOverrideError as err:
        logger.warning(
            "thread_id=%s pins model %r, which cannot be used (%s); the follow-up run uses the default",
            session.thread_id,
            session.agent_model,
            err,
        )
        return "", ""


def create_run(
    *,
    trigger_type: str,
    task_result_id: uuid.UUID | str | None,
    repo_id: str,
    ref: str = "",
    prompt: str = "",
    agent_model: str = "",
    agent_thinking_level: str = "",
    merge_request_iid: int | None = None,
    merge_request_web_url: str = "",
    scheduled_job: ScheduledJob | None = None,
    user: User | None = None,
    external_username: str = "",
    external_provider: str = "",
    external_uid: str = "",
    acts_as_user: bool = True,
    runs_alone: bool = False,
    muted: bool | None = None,
    batch_id: uuid.UUID | None = None,
    thread_id: str | None = None,
    title: str = "",
    sandbox_environment_id: str | None = None,
    status: str = RunStatus.READY,
    mcp_overrides: dict | None = None,
    plugin_overrides: dict | None = None,
    parent: Session | None = None,
    waits_for_id: uuid.UUID | None = None,
) -> Run:
    """Create a Session (idempotent) then a Run linked to it."""
    session = get_or_create_session(
        thread_id=thread_id or str(uuid.uuid4()),
        origin=trigger_type,
        repo_id=repo_id,
        ref=ref,
        user=user,
        external_username=external_username,
        external_provider=external_provider,
        external_uid=external_uid,
        title=title,
        agent_model=agent_model,
        agent_thinking_level=agent_thinking_level,
        sandbox_environment_id=sandbox_environment_id,
        scheduled_job=scheduled_job,
        merge_request_iid=merge_request_iid,
        mcp_overrides=mcp_overrides,
        plugin_overrides=plugin_overrides,
        parent=parent,
    )
    return Run.objects.create(
        session=session,
        trigger_type=trigger_type,
        status=status,
        task_result_id=task_result_id,
        user=user,
        external_username=external_username,
        external_provider=external_provider,
        external_uid=external_uid,
        acts_as_user=acts_as_user,
        runs_alone=runs_alone,
        repo_id=repo_id,
        ref=ref,
        prompt=prompt,
        agent_model=agent_model,
        agent_thinking_level=agent_thinking_level,
        muted=muted,
        batch_id=batch_id,
        title=title[: Run._meta.get_field("title").max_length],  # ty: ignore[missing-union-attribute]
        sandbox_environment_id=sandbox_environment_id,
        merge_request_iid=merge_request_iid,
        merge_request_web_url=merge_request_web_url,
        waits_for_id=waits_for_id,
    )


acreate_run = sync_to_async(create_run)


async def _aclaim_run(
    create: Callable[[str], Awaitable[Run]],
    *,
    target: RepoTarget,
    initial_status: str,
    stored_refs: list[dict],
    log_context: str,
    mcp_overrides: dict | None = None,
) -> Run | BatchSubmitFailure:
    """Create the run in ``initial_status``, then apply ``mcp_overrides`` and merge ``stored_refs`` into its session,
    for :func:`_astart_run`."""
    # Claim the session atomically by trying to create a READY row. The partial
    # unique constraint ``run_one_active_per_session`` raises IntegrityError
    # when a sibling (READY/RUNNING) is already active on this session — in that
    # case we fall back to QUEUED, no task enqueue.
    try:
        run = await create(initial_status)
    except IntegrityError:
        try:
            run = await create(RunStatus.QUEUED)
        except Exception as inner_err:
            logger.exception("%s: queued run creation failed for repo_id=%s", log_context, target.repo_id)
            return BatchSubmitFailure(
                repo_id=target.repo_id,
                ref=target.ref,
                error=f"RunCreationFailed: {type(inner_err).__name__}: {inner_err}",
            )
    except Exception as err:
        logger.exception("%s: run creation failed for repo_id=%s", log_context, target.repo_id)
        return BatchSubmitFailure(
            repo_id=target.repo_id, ref=target.ref, error=f"RunCreationFailed: {type(err).__name__}: {err}"
        )

    if mcp_overrides is not None and run.session.mcp_overrides != mcp_overrides:
        try:
            await _aset_session_mcp_overrides(run.session, mcp_overrides, run=run)
        except Exception as err:  # noqa: BLE001
            if not isinstance(err, SessionBusyError):
                logger.exception("%s: session MCP override update failed for repo_id=%s", log_context, target.repo_id)
            await amark_failed_and_advance(run, prefix="mcp_overrides_update_failed", err=err, log_context=log_context)
            return BatchSubmitFailure(repo_id=target.repo_id, ref=target.ref, error=run.error_message)
    if stored_refs:
        try:
            await _amerge_session_refs(run.session, stored_refs)
        except Exception as err:  # noqa: BLE001
            # A READY row left behind would hold the one-active-per-session claim forever
            # (never enqueued → run_finished never fires → siblings stay QUEUED).
            logger.exception("%s: session ref merge failed for repo_id=%s", log_context, target.repo_id)
            await amark_failed_and_advance(run, prefix="refs_merge_failed", err=err, log_context=log_context)
            return BatchSubmitFailure(repo_id=target.repo_id, ref=target.ref, error=run.error_message)
    return run


async def _astart_run(claimed: Run | BatchSubmitFailure, *, log_context: str) -> Run | BatchSubmitFailure:
    """Queue the task of a run :func:`_aclaim_run` created READY; a QUEUED one is left for the queue to start."""
    if isinstance(claimed, BatchSubmitFailure) or claimed.status == RunStatus.QUEUED:
        return claimed
    if (failure := await aenqueue_run(claimed, log_context=log_context)) is not None:
        return BatchSubmitFailure(
            repo_id=claimed.repo_id, ref=claimed.ref, error=claimed.error_message, task_enqueued=failure.task_enqueued
        )
    return claimed


async def _aenqueue_batch_title(
    *, batch_id: uuid.UUID, prompt: str, user: User | None, trigger_type: str, runs: list[Run]
) -> None:
    if not (runs and trigger_type in SessionOrigin.prompt_driven() and prompt):
        return
    try:
        await generate_batch_title_task.aenqueue(batch_id=str(batch_id), prompt=prompt)
    except Exception:  # noqa: BLE001
        logger.exception(
            "Failed to enqueue batch title task for batch_id=%s user=%s trigger=%s runs=%d",
            batch_id,
            user.pk if user is not None else None,
            trigger_type,
            len(runs),
        )


async def asubmit_batch_runs(
    *,
    user: User | None,
    prompt: str,
    repos: list[RepoTarget],
    agent_model: str = "",
    agent_thinking_level: str = "",
    muted: bool | None = None,
    trigger_type: str,
    scheduled_job: ScheduledJob | None = None,
    external_username: str = "",
    external_provider: str = "",
    external_uid: str = "",
    acts_as_user: bool = True,
    thread_id: str | None = None,
    mcp_overrides: dict | None = None,
    plugin_overrides: dict | None = None,
    references: Sequence[RefIn] | None = None,
    parent: Session | None = None,
    batch_id: uuid.UUID | None = None,
) -> BatchSubmitResult:
    """Enqueue N ``run_job_task`` instances sharing a ``batch_id``; record N ``Run`` rows.

    Each ``RepoTarget`` carries its own ``sandbox_environment_id`` (resolved upstream by
    :func:`sandbox_envs.selection.aresolve_repo_envs` or its sync wrapper), so the batch can mix per-repo envs,
    and may carry its own ``prompt``, which replaces ``prompt`` for that repository; ``prompt`` still titles the batch.
    A target's ``references`` add to ``references`` for its run, and one with ``waits_for_run_id`` is created QUEUED
    and left for the queue to start once that run finishes.
    ``parent`` is the coordinator session a delegated batch's new sessions hang under, and ``batch_id`` the batch the
    caller minted for them when other runs join it (a coordinator's leg follow-ups); a fresh one without. A
    ``thread_id`` naming an existing session posts a ``follow_up_job`` to its inbox instead
    (:func:`_asubmit_follow_up`).

    ``plugin_overrides`` are the plugin switches each new session stores; an existing one keeps its own.

    ``external_*`` name the platform account a run is attributed to. A run that doesn't act as its ``user``
    (``acts_as_user=False``, a CI identity token's, whose access the platform proved) loads none of their personal
    tools, and their access is not checked.

    Best-effort: a per-repo failure (run creation, refs merge, enqueue or link) lands in
    ``result.failed`` while siblings continue. Every row is created before any task is queued.
    """
    _validate(repos)
    if user is not None and acts_as_user:
        await aassert_repo_access(user, [target.repo_id for target in repos])
    if thread_id is not None:
        if not thread_id:
            raise ValueError("thread_id must be a non-empty UUID string")
        try:
            uuid.UUID(thread_id)
        except (ValueError, TypeError) as err:
            raise ValueError("thread_id must be a UUID string") from err
        if len(repos) != 1:
            raise ValueError("thread_id continuation requires exactly one repo")
    stored_refs = [ref.to_stored() for ref in references or []]
    if any(len(stored_refs) + len(target.references) > MAX_REFS_PER_SUBMISSION for target in repos):
        raise ValueError(f"references exceeds the maximum of {MAX_REFS_PER_SUBMISSION}")
    batch_id = batch_id or uuid.uuid4()

    if thread_id is not None and (session := await Session.objects.filter(pk=thread_id).afirst()) is not None:
        follow_up = await _asubmit_follow_up(
            session,
            repos[0],
            user=user,
            prompt=prompt,
            trigger_type=trigger_type,
            agent_model=agent_model,
            agent_thinking_level=agent_thinking_level,
            muted=muted,
            references=[*stored_refs, *(ref.to_stored() for ref in repos[0].references)],
            mcp_overrides=mcp_overrides,
        )
        return BatchSubmitResult(batch_id=batch_id, outcomes=[follow_up])

    schedule_run_base = 0
    if trigger_type == SessionOrigin.SCHEDULE and scheduled_job is not None:
        schedule_run_base = await Run.objects.filter(session__scheduled_job=scheduled_job).acount()

    async def _create_one(idx: int, target: RepoTarget) -> Run | BatchSubmitFailure:
        effective_thread_id = thread_id or str(uuid.uuid4())

        run_title = ""
        if trigger_type == SessionOrigin.SCHEDULE and scheduled_job is not None:
            run_title = f"{scheduled_job.name} · run #{schedule_run_base + idx + 1}"

        common_kwargs: dict = {
            "trigger_type": trigger_type,
            "repo_id": target.repo_id,
            "ref": target.ref,
            "prompt": target.prompt or prompt,
            "agent_model": agent_model,
            "agent_thinking_level": agent_thinking_level,
            "scheduled_job": scheduled_job,
            "user": user,
            "external_username": external_username,
            "external_provider": external_provider,
            "external_uid": external_uid,
            "acts_as_user": acts_as_user,
            "muted": muted,
            "batch_id": batch_id,
            "thread_id": effective_thread_id,
            "title": run_title,
            "sandbox_environment_id": target.sandbox_environment_id,
            "mcp_overrides": mcp_overrides,
            "plugin_overrides": plugin_overrides,
            "parent": parent,
            "waits_for_id": target.waits_for_run_id,
        }
        initial_status = RunStatus.QUEUED if target.waits_for_run_id is not None else RunStatus.READY

        return await _aclaim_run(
            lambda status: acreate_run(**common_kwargs, task_result_id=None, status=status),
            target=target,
            initial_status=initial_status,
            stored_refs=[*stored_refs, *(ref.to_stored() for ref in target.references)],
            mcp_overrides=mcp_overrides,
            log_context="submit_batch_runs",
        )

    async def _start_one(created: Run | BatchSubmitFailure | BaseException) -> Run | BatchSubmitFailure | BaseException:
        if isinstance(created, BaseException):
            return created
        return await _astart_run(created, log_context="submit_batch_runs")

    # return_exceptions=True guards against BaseException (CancelledError, etc.) aborting the
    # whole batch; _create_one and _start_one already catch Exception themselves.
    created = await asyncio.gather(*[_create_one(i, t) for i, t in enumerate(repos)], return_exceptions=True)
    # A delegated leg that finishes at once must find all its siblings' rows (DelegatedBatch.resume_after).
    started = await asyncio.gather(*[_start_one(c) for c in created], return_exceptions=True)

    outcomes: list[Run | BatchSubmitFailure] = []
    for target, outcome in zip(repos, started, strict=True):
        if isinstance(outcome, BaseException):
            logger.error("submit_batch_runs: unexpected exception for repo_id=%s", target.repo_id, exc_info=outcome)
            outcomes.append(
                BatchSubmitFailure(repo_id=target.repo_id, ref=target.ref, error=f"{type(outcome).__name__}: {outcome}")
            )
        else:
            outcomes.append(outcome)
    result = BatchSubmitResult(batch_id=batch_id, outcomes=outcomes)
    await _aenqueue_batch_title(
        batch_id=batch_id, prompt=prompt, user=user, trigger_type=trigger_type, runs=result.runs
    )
    return result


async def _asubmit_follow_up(
    session: Session,
    target: RepoTarget,
    *,
    user: User | None,
    prompt: str,
    trigger_type: str,
    agent_model: str,
    agent_thinking_level: str,
    muted: bool | None,
    references: list[dict],
    mcp_overrides: dict | None,
) -> Run | BatchSubmitFailure:
    """Hand a job for an existing session to its inbox: the run the drain started for it when the session was idle,
    or the session's next run for its branch, which other jobs on that branch may share, also when the slot was claimed
    between the post and its drain. Its references join the session when a run takes it; ``mcp_overrides`` replace the
    session's before it is posted, and only while no run on the session is unfinished."""
    from sessions.inbox import kinds
    from sessions.inbox.post import Inbox

    if target.repo_id != session.repo_id:
        return BatchSubmitFailure(
            repo_id=target.repo_id, ref=target.ref, error=f"thread_id belongs to the repository {session.repo_id}"
        )
    payload: dict = {"prompt": target.prompt or prompt, "trigger_type": trigger_type, "ref": target.ref}
    if agent_model:
        payload |= {"agent_model": agent_model, "agent_thinking_level": agent_thinking_level}
    if references:
        payload["references"] = references
    if muted is not None:
        payload["muted"] = muted
    if target.sandbox_environment_id:
        payload["sandbox_environment_id"] = str(target.sandbox_environment_id)
    if mcp_overrides is not None and session.mcp_overrides != mcp_overrides:
        try:
            await _aset_session_mcp_overrides(session, mcp_overrides)
        except Exception as err:
            if not isinstance(err, SessionBusyError):
                logger.exception("submit_batch_runs: session MCP override update failed for thread_id=%s", session.pk)
            return BatchSubmitFailure(
                repo_id=target.repo_id,
                ref=target.ref,
                error=f"mcp_overrides_update_failed: {type(err).__name__}: {err}",
            )
    try:
        result = await Inbox(session.thread_id).apost(
            kind=EventKind.FOLLOW_UP_JOB,
            source_key=kinds.SourceKey.job(uuid.uuid4()),
            payload=payload,
            wake=True,
            ref=target.ref,
            author=user,
        )
    except Exception as err:
        logger.exception("submit_batch_runs: follow-up failed for thread_id=%s", session.thread_id)
        return BatchSubmitFailure(
            repo_id=target.repo_id, ref=target.ref, error=f"FollowUpFailed: {type(err).__name__}: {err}"
        )
    if result.run_id is not None:
        run = await Run.objects.aget(pk=result.run_id)
        if not run.error_message.startswith((ENQUEUE_FAILED_PREFIX, LINK_FAILED_PREFIX)):
            return run
        logger.warning(
            "submit_batch_runs: follow-up event=%s on thread_id=%s did not start: run=%s was never handed to a worker",
            result.event.pk,
            session.thread_id,
            run.pk,
        )
        return BatchSubmitFailure(repo_id=target.repo_id, ref=target.ref, error="FollowUpNotStarted: not_started")
    if (run := await Inbox(session.thread_id).aattach_next_run(result.event)) is not None:
        return run
    # The caller is told the job failed, so a later drain must not start it after all.
    if await InboxEvent.objects.filter(pk=result.event.pk, state=EventState.PENDING).aupdate(
        state=EventState.DISMISSED, updated_at=timezone.now()
    ):
        await asession_changed(session.thread_id)
    event = await InboxEvent.objects.aget(pk=result.event.pk)
    if event.run_id is not None:
        return await Run.objects.aget(pk=event.run_id)
    logger.warning(
        "submit_batch_runs: follow-up event=%s on thread_id=%s did not start (state=%s, failure=%s)",
        event.pk,
        session.thread_id,
        event.state,
        event.failure,
    )
    return BatchSubmitFailure(
        repo_id=target.repo_id, ref=target.ref, error=f"FollowUpNotStarted: {event.failure or 'not_started'}"
    )


def submit_batch_runs(**kwargs) -> BatchSubmitResult:
    """Sync wrapper around :func:`asubmit_batch_runs` for cron and sync views."""
    return async_to_sync(asubmit_batch_runs)(**kwargs)


async def alist_user_runs(
    user,
    *,
    repo_id: str | None = None,
    status: str | None = None,
    limit: int = 20,
    before: tuple[datetime, uuid.UUID] | None = None,
) -> list[Run]:
    """Return ``user``'s runs, newest first, optionally filtered by repo/status.

    Capped at ``limit`` rows. Callers needing truncation/pagination should pass
    ``limit + 1`` and trim. ``before`` is a keyset cursor ``(created_at, id)`` of the
    last row already seen; only rows strictly older (in ``-created_at, -id`` order) are
    returned, so pagination is stable even as new rows arrive at the head. The ``id``
    tie-break is required because a batch submit stamps several rows with the same
    ``created_at``. Backed by ``run_user_created_idx`` (user, -created_at).
    """
    qs = Run.objects.filter(user=user)
    if repo_id:
        qs = qs.filter(repo_id=repo_id)
    if status:
        qs = qs.filter(status=status)
    if before is not None:
        created_at, last_id = before
        qs = qs.filter(Q(created_at__lt=created_at) | Q(created_at=created_at, id__lt=last_id))
    return [run async for run in qs.order_by("-created_at", "-id")[:limit]]
