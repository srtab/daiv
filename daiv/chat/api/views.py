import logging
import time
import uuid
from typing import TYPE_CHECKING, Annotated, Any

from django.contrib import messages
from django.http import Http404, HttpRequest
from django.utils.translation import gettext as _

from ag_ui.core import RunAgentInput  # noqa: TC002
from ag_ui.core.events import CustomEvent, EventType, RunFinishedEvent, RunStartedEvent
from asgiref.sync import sync_to_async
from mcp_connectors.selection import (
    apply_switches,
    build_selection_pool,
    parse_plugin_switches,
    submitted_server_overrides,
)
from ninja import Router, Schema
from ninja.errors import HttpError
from ninja.security import django_auth
from plugins.models import Plugin
from pydantic import BaseModel, Field, StringConstraints, TypeAdapter, ValidationError
from sandbox_envs.selection import aresolve_repo_envs, resolve_env_for_run
from sessions.admission import AdmissionError, RepoAccessError, aassert_repo_access, aresolve_environment
from sessions.api.refusals import admission_refusal
from sessions.executor.lock import SessionLock, session_activity, stale_cutoff
from sessions.inbox import kinds
from sessions.inbox.chat_claim import ChatClaim
from sessions.inbox.complete import RunEnd
from sessions.inbox.next_runs import NextRuns
from sessions.inbox.post import Inbox
from sessions.live import relay
from sessions.models import EventKind, InboxEvent, Run, RunStatus, Session, SessionOrigin
from sessions.multi_repo import SharedSessionError, asubmit_jobs, validate_shared_repos
from sessions.services import RepoTarget
from sessions.spend import build_session_spend
from sessions.validators import validate_repo_list

from accounts.api.security import AuthBearer
from automation.agent.validators import AgentOverrideError, ensure_agent_model_available, validate_agent_override
from codebase.authorization import can_view
from codebase.base import RepoId, normalize_repo_id
from core.api.throttling import JobsRateThrottle
from core.constants import CANCELLED_BY_USER_MESSAGE
from core.sse import (
    KEEP_ALIVE_FRAME,
    STREAM_MAX_DURATION_S,
    data_frame,
    end_frame,
    retry_frame,
    sse_response,
    stream_query,
)

from . import runner
from .streaming import ChatRunStreamer, arelease_turn, start_chat_run
from .threads import ChatSessionService, _extract_last_user_message, _extract_last_user_message_id

if TYPE_CHECKING:
    from sandbox_envs.models import SandboxEnvironment

logger = logging.getLogger("daiv.chat")

HEADER_REPO_ID = "X-Repo-ID"
HEADER_REF = "X-Ref"
HEADER_SANDBOX_ENV = "X-Sandbox-Env"

chat_router = Router(tags=["chat"], auth=[AuthBearer(), django_auth])

# SSE reader tuning. The 300s duration cap (``core.sse``) closes the response
# *without* an end frame — EventSource then auto-reconnects with Last-Event-ID,
# which keeps long runs streaming while bounding per-connection worker occupancy.
STREAM_BLOCK_MS = 15_000
STREAM_DRAIN_BLOCK_MS = 500


@stream_query
def _session_slot(thread_id: str) -> dict | None:
    return Session.objects.filter(thread_id=thread_id).values("active_run_id", "last_active_at").first()


async def _run_event_frames(thread_id: str, run_id: str, last_id: str):
    """Replay + live-tail a run's relay stream as SSE frames.

    Every data frame carries the Redis entry id as the SSE ``id:`` so browsers
    resume via ``Last-Event-ID``. Terminal ``event: end`` frames tell the client
    to stop reconnecting; hitting the duration cap closes silently on purpose
    (the browser reconnects and resumes).

    Liveness: when the stream goes quiet we probe the session slot. Holder
    released → drain the tail briefly (the sentinel may still be in flight,
    since ``events()`` releases the lock before the runner publishes it), then
    finish. Holder present but heartbeat-stale → the writer is dead; tell the
    client instead of hanging forever.

    A relay/DB error mid-tail emits an ``event: end`` with ``reason: "error"``
    rather than letting the generator raise: an unframed abort is indistinguishable
    from a transient drop to the browser's EventSource, which would then reconnect
    forever against a still-broken backend. The explicit terminal frame stops it.
    """
    yield retry_frame(2000)
    start = time.monotonic()
    released_drain = False
    run_relay = relay.RunRelay(thread_id, run_id)

    try:
        while (time.monotonic() - start) < STREAM_MAX_DURATION_S:
            block_ms = STREAM_DRAIN_BLOCK_MS if released_drain else STREAM_BLOCK_MS
            entries = await run_relay.read_events(last_id, block_ms=block_ms)
            if entries:
                for entry in entries:
                    last_id = entry.id
                    if entry.is_end:
                        yield end_frame("finished")
                        return
                    yield data_frame(entry.data, event_id=entry.id)
                continue

            if released_drain:
                yield end_frame("finished")
                return

            session = await _session_slot(thread_id)
            if session is None or session["active_run_id"] != run_id:
                released_drain = True
                continue
            if session["last_active_at"] < stale_cutoff():
                yield end_frame("stale")
                return
            yield KEEP_ALIVE_FRAME
    except Exception:
        logger.exception("chat: relay tail failed for thread_id=%s run_id=%s", thread_id, run_id)
        yield end_frame("error")


@chat_router.get("/stream", url_name="chat_run_stream")
async def stream_run_events(request: HttpRequest, thread_id: str, run_id: str):
    """Resumable SSE stream of a session run's AG-UI events, whatever started the run (chat, job, webhook or schedule).

    Replays from the start (or from the ``Last-Event-ID`` header on browser
    reconnect) and tails live until the run's terminal sentinel. Authorization
    is thread visibility: the relay key embeds the thread id, so a run id from
    another thread reads an empty stream even if guessed.
    """
    user = request.auth  # ty: ignore[missing-attribute]
    if not await sync_to_async(lambda: Session.objects.visible_to(user).filter(thread_id=thread_id).exists())():
        raise HttpError(404, "Thread not found")
    last_id = request.headers.get("Last-Event-ID") or "0-0"
    return sse_response(_run_event_frames(thread_id, run_id, last_id))


class QueuedMessage(Schema):
    """A message sent while the session was busy: the inbox event holding it, and the run that will answer it."""

    event_id: str
    run_id: str | None
    position: str = "next"

    @classmethod
    def holding(cls, event: InboxEvent) -> QueuedMessage:
        return cls(event_id=str(event.pk), run_id=str(event.run_id) if event.run_id else None)


class RunHandle(Schema):
    """The default ``POST /completions`` response: a pointer to the detached run.

    Every subsequent ``GET /stream`` / ``POST /cancel`` call is built from this
    pair, so it's a durable client contract (unlike the trivial probe dicts other
    endpoints return) and gets a schema of its own — mirroring ``CancelIn``. ``queued`` is set instead of a run
    starting when the session was busy: the message waits for the session's next run.
    """

    run_id: str
    thread_id: str
    queued: QueuedMessage | None = None


@chat_router.post(
    "/completions",
    response=RunHandle,
    exclude_none=True,
    throttle=[JobsRateThrottle()],
    url_name="completions",
    openapi_extra={
        "parameters": [
            {"in": "header", "name": HEADER_REPO_ID, "schema": {"type": "string"}, "required": True},
            {"in": "header", "name": HEADER_REF, "schema": {"type": "string"}, "required": False},
            {"in": "header", "name": HEADER_SANDBOX_ENV, "schema": {"type": "string"}, "required": False},
        ]
    },
)
async def create_chat_completion(request: HttpRequest, input_data: RunAgentInput):
    """AG-UI streaming endpoint. First sight of a ``thread_id`` creates its ``Session``
    under the authenticated caller; subsequent requests must be able to see it (a
    webhook-origin session with ``user=None`` is continuable by anyone with visibility).
    ``SessionLock.try_claim`` atomically claims the per-session run slot. When the session is busy — the slot is
    held, a next run is queued, or another run is waiting to start — or the page sent it mid-run (``queue`` in
    ``forwarded_props``), the message is not refused: it becomes a ``chat_message`` inbox event that joins the
    session's next run, and the response says so (``queued``, or a ``daiv.queued`` event on the stream). An idle
    turn takes the session's pending remembered events as its context.

    Runs execute detached (see ``chat.api.runner``); the response is a run handle (JSON) or an
    inline relay tail (``Accept: text/event-stream``).

    ``forwarded_props.repos`` (``[{repo_id, ref}]``) opens a new session over several repositories: first turn
    only, its first entry must match ``X-Repo-ID``/``X-Ref``, and a continuation ignores it.
    """
    repo_id = normalize_repo_id(request.headers.get(HEADER_REPO_ID, ""))
    if not repo_id:
        raise Http404("Repository ID not found")
    # Blank runs on the default branch: a job submitted without a ref leaves its session's ref blank.
    ref = request.headers.get(HEADER_REF) or ""

    user = request.auth  # ty: ignore[missing-attribute]
    thread_id = input_data.thread_id
    run_id = input_data.run_id

    forwarded = getattr(input_data, "forwarded_props", None) or {}
    targets = await _arequested_repos(forwarded.get("repos"), thread_id=thread_id, repo_id=repo_id, ref=ref)
    try:
        await aassert_repo_access(user, [target.repo_id for target in targets])
    except RepoAccessError as err:
        # Opaque 404: don't confirm the repo's existence to unauthorized callers.
        raise Http404(str(err)) from err

    try:
        agent_model, agent_thinking_level = validate_agent_override(
            forwarded.get("agent_model"), forwarded.get("agent_thinking_level")
        )
    except AgentOverrideError as err:
        raise HttpError(400, str(err)) from err

    submitted = await _atools_selection(user, thread_id, forwarded.get("mcp_servers"), forwarded.get("plugins"))

    env_header = request.headers.get(HEADER_SANDBOX_ENV)
    try:
        env_obj = await aresolve_environment(user, env_header)
    except AdmissionError as err:
        raise HttpError(400, str(err)) from err
    explicit_env_id = str(env_obj.id) if env_obj else None
    # Auto: snapshot the resolved env at session creation so the stored env matches what ran.
    # Existing sessions keep their original env (get_or_create_for_user only applies on create);
    # this resolution still runs on every request but is discarded for existing sessions.
    auto_resolved = env_obj is None
    if auto_resolved:
        env_obj = await resolve_env_for_run(user=user, repo_id=repo_id)
        logger.debug(
            "chat: auto-resolved env=%s for repo=%s user=%s", env_obj.id if env_obj else None, repo_id, user.pk
        )
    if len(targets) > 1:
        targets = await aresolve_repo_envs(user=user, repos=targets, explicit_env_id=explicit_env_id)

    session, created = await ChatSessionService.get_or_create_for_user(
        user=user,
        thread_id=thread_id,
        repo_id=repo_id,
        ref=ref,
        input_data=input_data,
        sandbox_environment=env_obj,
        agent_model=agent_model,
        agent_thinking_level=agent_thinking_level,
        **submitted,
        extra_repos=targets[1:],
    )
    # Ownership: an existing session must be visible to the caller. A webhook-origin
    # session (user=None) is visible to anyone who can see it, so "continue as chat"
    # is just typing into any visible session — this replaces the old
    # ``thread.user_id != user.id`` equality check and the ChatThreadFromActivity bridge.
    if not created and not await Session.objects.by_owner(user).filter(pk=session.pk).aexists():
        raise HttpError(403, "Thread not found")
    if not created and not await sync_to_async(session.submodules_readable_by)(user):
        raise HttpError(404, "Thread not found")
    if not created and session.archived_at is not None:
        raise HttpError(400, "This session is archived. Unarchive it to send follow-ups.")
    if not created:
        if repo_id.casefold() != session.repo_id.casefold():
            raise HttpError(400, "This session's repository can't be changed. Start a new session to work on another.")
        repo_ids = await session.arepo_ids()
        if repo_ids != [repo_id]:
            try:
                await aassert_repo_access(user, repo_ids)
            except RepoAccessError as err:
                raise Http404(str(err)) from err
        repo_id = session.repo_id
        # The page sends the branch it last showed, which its session may have left since.
        ref = await sync_to_async(session.branch_unless_left)(ref)

    # Re-validate the pinned override before any other gate: a Provider row may
    # have been disabled or renamed since the session was created, OR a thinking
    # level enum value may have been dropped. Surface a typed 400 first so the
    # user gets the actionable "start a new thread" hint — even when they also
    # tried to send a divergent override, the pinned model is the blocker.
    # ``validate_agent_override`` is a no-op when both fields are empty, so the
    # call is unconditional.
    try:
        validate_agent_override(session.agent_model, session.agent_thinking_level)
    except AgentOverrideError as err:
        raise HttpError(
            400, f"The model pinned to this thread is no longer available: {err}. Start a new thread to pick another."
        ) from err

    # Submit-time gate: refuse the call when no model can be resolved at runtime, so the
    # configuration gap surfaces here instead of exploding mid-stream.
    try:
        await sync_to_async(ensure_agent_model_available)(session.agent_model, [repo_id])
    except AgentOverrideError as err:
        raise HttpError(400, str(err)) from err

    # First-turn pin: an existing session keeps the override that was set on creation.
    # If the client supplies a divergent override (e.g. a bot bypassing the locked
    # composer pill), reject with 409 rather than silently running the pinned value.
    # Empty client values mean "no override supplied" and never count as a divergence.
    if not created and (
        (agent_model and agent_model != session.agent_model)
        or (agent_thinking_level and agent_thinking_level != session.agent_thinking_level)
    ):
        raise HttpError(
            409,
            "Agent override is pinned for this thread; remove agent_model / agent_thinking_level"
            " from forwarded_props or start a new thread to change it.",
        )

    prompt = _extract_last_user_message(input_data)
    user_message_id = _extract_last_user_message_id(input_data)
    message_id = user_message_id or run_id
    if (
        forwarded.get("queue") is True
        or await _waiting_to_start(session)
        or await NextRuns(session).ais_busy()
        or not await SessionLock.try_claim(thread_id, run_id)
    ):
        queued = await _queue_message(
            thread_id, user=user, prompt=prompt, message_id=message_id, tools_selection={} if created else submitted
        )
        if "text/event-stream" in (request.headers.get("accept") or ""):
            return sse_response(_queued_frames(thread_id, run_id, queued))
        return {"run_id": run_id, "thread_id": thread_id, "queued": queued}
    chat_run: Run | None = None
    started = False
    try:
        await ChatClaim(thread_id, run_id).atake()

        # The Tools selection is not pinned — every run re-resolves it — so any turn may retune it.
        # Gated on the claim so a rejected duplicate remembers nothing.
        stored = {"mcp_overrides": session.mcp_overrides, "plugin_overrides": session.plugin_overrides}
        tools_selection = stored | submitted
        if tools_selection != stored:
            await ChatSessionService.set_tools_selection(thread_id, **submitted)

        # Only emit the resolved-env hint when:
        # - The client sent Auto (empty/missing header) AND we resolved something for them, AND
        # - This is a newly-created session (so the resolved env *is* what the run is using —
        #   on an existing-session Auto submit, the resolved env_obj is discarded in favour of
        #   the session's stored env, and lying about it would mis-stamp the locked pill).
        auto_resolved_env: dict[str, str] | None = None
        if auto_resolved and created and env_obj is not None:
            auto_resolved_env = _env_payload(env_obj)

        # Recorded before the answer, so the session page the browser loads next already shows the turn.
        chat_run = await start_chat_run(
            session_id=thread_id, user_id=user.pk, prompt=prompt, repo_id=repo_id, ref=ref, message_id=user_message_id
        )
        streamer = ChatRunStreamer(
            repo_id=repo_id,
            ref=ref,
            thread_id=thread_id,
            run_id=run_id,
            input_data=input_data,
            chat_run=chat_run,
            user_id=user.pk,
            prompt=prompt,
            sandbox_environment_id=(str(session.sandbox_environment_id) if session.sandbox_environment_id else None),
            agent_model=session.agent_model or None,
            agent_thinking_level=session.agent_thinking_level or None,
            **tools_selection,
            external_refs=session.external_references(),
            auto_resolved_env=auto_resolved_env,
        )
        # The run is detached from this request: it executes as a background task
        # and publishes to the relay, so a client disconnect no longer kills it.
        try:
            runner.supervisor.spawn(streamer)
        except RuntimeError as err:
            # ``spawn`` rejects a run_id already live in this process's registry. A client can
            # reuse a run_id across threads, which ``try_claim``'s per-thread slot doesn't catch.
            raise HttpError(409, "A run with this run_id is already in progress.") from err
        started = True
    finally:
        if not started:
            await _abandon_turn(thread_id, run_id, chat_run=chat_run)

    if "text/event-stream" in (request.headers.get("accept") or ""):
        # AG-UI protocol compatibility: SSE callers get the same relay-backed
        # frames inline. Dropping this response only drops the tail (the detached
        # run keeps going). Note the 300s duration cap closes without an end frame:
        # a browser EventSource auto-reconnects with Last-Event-ID, but a raw AG-UI
        # client that doesn't must reconnect via ``GET /stream`` with a
        # ``Last-Event-ID`` header to resume a run longer than the cap.
        return sse_response(_run_event_frames(thread_id, run_id, "0-0"))
    return {"run_id": run_id, "thread_id": thread_id}


async def _amcp_overrides(user, raw: object, thread_id: str | None = None) -> dict[str, str] | None:
    """The submitted server switches applied to those ``thread_id``'s session stores, or ``None`` when none were sent,
    which keeps the stored or default servers."""
    if raw is None:
        return None
    stored = await _astored_overrides("mcp_overrides", thread_id)
    pool = await sync_to_async(build_selection_pool)(user.pk)
    try:
        return submitted_server_overrides(raw, pool, stored)
    except ValueError as err:
        raise HttpError(400, str(err)) from err


async def _aplugin_overrides(user, raw: object, thread_id: str | None = None) -> dict[str, str] | None:
    """The submitted plugin switches applied to those ``thread_id``'s session stores, or ``None`` when none were
    sent."""
    if raw is None:
        return None
    try:
        switches = parse_plugin_switches(raw)
    except ValueError as err:
        raise HttpError(400, str(err)) from err
    stored = await _astored_overrides("plugin_overrides", thread_id)
    return apply_switches(switches, [plugin async for plugin in Plugin.objects.pool_for(user.pk)], stored)


async def _astored_overrides(field: str, thread_id: str | None) -> dict[str, str]:
    if thread_id is None:
        return {}
    return await Session.objects.filter(thread_id=thread_id).values_list(field, flat=True).afirst() or {}


async def _atools_selection(user, thread_id: str, mcp_servers: object, plugins: object) -> dict[str, dict[str, str]]:
    """The session fields a turn's Tools selection sets: only those whose switches were sent."""
    submitted = {
        "mcp_overrides": await _amcp_overrides(user, mcp_servers, thread_id),
        "plugin_overrides": await _aplugin_overrides(user, plugins, thread_id),
    }
    return {field: overrides for field, overrides in submitted.items() if overrides is not None}


class HandOffIn(Schema):
    prompt: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
    repos: list[dict]
    agent_model: str = ""
    agent_thinking_level: str = ""
    sandbox_environment_id: str | None = None
    mcp_servers: Any = None
    plugins: Any = None


class HandOffFailure(Schema):
    repo_id: str
    ref: str
    error: str
    task_enqueued: bool


class HandOffOut(Schema):
    batch_id: str
    failed: list[HandOffFailure]


@chat_router.post(
    "/batches",
    response={202: HandOffOut, 400: dict, 404: dict, 503: dict},
    throttle=[JobsRateThrottle()],
    url_name="chat_batches",
)
async def create_hand_off(request: HttpRequest, payload: HandOffIn):
    """Hand ``prompt`` off to one background session per repository, as the composer's **Hand off** does; the
    sessions are Background Runs, submitted like jobs. A partial failure also leaves a warning for the sessions list
    the page opens next."""
    try:
        repos = [RepoTarget(entry["repo_id"], entry["ref"]) for entry in validate_repo_list(payload.repos)]
    except ValueError as err:
        return 400, {"detail": str(err)}
    user = request.auth  # ty: ignore[missing-attribute]
    overrides = await _amcp_overrides(user, payload.mcp_servers)
    switches = {name: state == "on" for name, state in overrides.items()} if overrides is not None else None
    plugin_overrides = await _aplugin_overrides(user, payload.plugins)
    try:
        result = await asubmit_jobs(
            user=user,
            repos=repos,
            shared=False,
            thread_id=None,
            prompt=payload.prompt,
            agent_model=payload.agent_model or None,
            agent_thinking_level=payload.agent_thinking_level or None,
            environment=payload.sandbox_environment_id or None,
            muted=None,
            trigger_type=SessionOrigin.UI_JOB,
            references=None,
            mcp_overrides=switches,
            plugin_overrides=plugin_overrides,
        )
    except AdmissionError as err:
        return admission_refusal(err)
    except Exception:
        logger.exception(
            "Failed to submit hand-off", extra={"user_pk": user.pk, "repos": [target.repo_id for target in repos]}
        )
        return 503, {"detail": _("Failed to submit the run. Please try again in a moment.")}

    # A failure whose task was enqueued still runs, so it is neither refused nor worth a retry.
    lost = [failure for failure in result.failed if not failure.task_enqueued]
    lost_ids = ", ".join(failure.repo_id for failure in lost)
    if len(lost) == len(result.outcomes):
        return 503, {"detail": _("No repository could be submitted: %(ids)s") % {"ids": lost_ids}}
    if lost:
        messages.warning(
            request, _("Some repositories failed to submit: %(ids)s") % {"ids": lost_ids}, fail_silently=True
        )
    failed = [
        HandOffFailure(repo_id=f.repo_id, ref=f.ref, error=f.error, task_enqueued=f.task_enqueued)
        for f in result.failed
    ]
    return 202, HandOffOut(batch_id=str(result.batch_id), failed=failed)


class ForwardedRepo(BaseModel):
    repo_id: RepoId
    ref: str = ""


_FORWARDED_REPOS = TypeAdapter(Annotated[list[ForwardedRepo], Field(min_length=1)])


def parse_forwarded_repos(raw: object, *, repo_id: str, ref: str) -> list[RepoTarget]:
    """The repositories a first turn opens its session over, main one first."""
    try:
        entries = _FORWARDED_REPOS.validate_python(raw)
    except ValidationError as err:
        raise HttpError(400, "repos must be a list of {repo_id, ref} objects") from err
    targets = [RepoTarget(entry.repo_id, entry.ref) for entry in entries]
    if (targets[0].repo_id, targets[0].ref) != (repo_id, ref):
        raise HttpError(400, "repos must start with the X-Repo-ID repository and ref")
    try:
        validate_shared_repos(targets, continuation=False)
    except SharedSessionError as err:
        raise HttpError(400, str(err)) from err
    return targets


async def _arequested_repos(raw: object, *, thread_id: str, repo_id: str, ref: str) -> list[RepoTarget]:
    """The turn's repositories, main one first: ``raw`` on a thread's first turn, else the headers' one."""
    if raw is None or await Session.objects.filter(pk=thread_id).aexists():
        return [RepoTarget(repo_id, ref)]
    return parse_forwarded_repos(raw, repo_id=repo_id, ref=ref)


def _env_payload(env: SandboxEnvironment) -> dict[str, str]:
    return {"id": str(env.id), "name": str(env.name), "scope": str(env.scope)}


async def _abandon_turn(thread_id: str, run_id: str, *, chat_run: Run | None) -> None:
    """Take back a turn that never started: withdraw its ``Run``, if recorded, then ``arelease_turn``, so its claimed
    slot doesn't wedge the session until stale takeover (STALE_RUN_MINUTES). A failed withdraw is logged."""
    if chat_run is not None:
        try:
            await RunEnd(chat_run).awithdraw()
        except Exception:
            logger.exception("chat: could not take back the run run_id=%s recorded on thread_id=%s", run_id, thread_id)
    await arelease_turn(thread_id, run_id)


async def _waiting_to_start(session: Session) -> bool:
    unfinished = [run async for run in session.runs.exclude(status__in=RunStatus.terminal())]  # ty: ignore[missing-attribute]
    return session_activity(session, unfinished).waiting  # ty: ignore[invalid-explicit-return]


async def _queue_message(thread_id: str, *, user, prompt: str, message_id: str, tools_selection: dict) -> QueuedMessage:
    """Hold a message sent while the session is busy as a ``chat_message`` event for its next run, with the Tools
    selection it was sent with, which the session takes when that run does."""
    payload: dict = {"text": prompt, "agui_message_id": message_id, **tools_selection}
    result = await Inbox(thread_id).apost(
        kind=EventKind.CHAT_MESSAGE,
        source_key=kinds.SourceKey.chat(message_id),
        payload=payload,
        wake=True,
        author=user,
    )
    return QueuedMessage.holding(result.event)


def _queued_frames(thread_id: str, run_id: str, queued: QueuedMessage):
    """The well-formed AG-UI stream a queued message answers with: the run starts, says it is queued, and finishes
    with no assistant content."""
    events = (
        RunStartedEvent(type=EventType.RUN_STARTED, thread_id=thread_id, run_id=run_id),
        CustomEvent(type=EventType.CUSTOM, name="daiv.queued", value=queued.model_dump()),
        RunFinishedEvent(type=EventType.RUN_FINISHED, thread_id=thread_id, run_id=run_id),
    )
    for event in events:
        yield data_frame(event.model_dump_json(by_alias=True, exclude_none=True))
    yield end_frame("finished")


class CancelIn(Schema):
    thread_id: str
    run_id: str


@chat_router.post("/cancel", response=dict, url_name="chat_run_cancel")
async def cancel_chat_run(request: HttpRequest, payload: CancelIn):
    """Explicitly stop the run holding a session's slot: a chat turn, or a background run of a session the caller
    owns (a job, a webhook run, or a run the session's inbox started).

    Required because disconnects no longer cancel runs: for a chat turn the Redis flag stops the run within
    seconds wherever it executes, and the local task cancel is immediate when the run lives in this process;
    a background run is asked to stop through ``RunManager.cancel``, which its task checks.
    """
    user = request.auth  # ty: ignore[missing-attribute]
    session = await Session.objects.by_owner(user).filter(thread_id=payload.thread_id).afirst()
    if session is None:
        raise HttpError(404, "Thread not found")
    if session.active_run_id != payload.run_id:
        raise HttpError(409, "Run is not in flight for this thread")

    if (background := await _background_run(session, payload.run_id)) is not None:
        cancelled = await sync_to_async(Run.objects.cancel)(background, message=CANCELLED_BY_USER_MESSAGE)
        return {"cancelled": cancelled, "local": False}

    await relay.RunRelay(payload.thread_id, payload.run_id).request_cancel()
    cancelled_locally = runner.supervisor.cancel_local(payload.run_id)
    return {"cancelled": True, "local": cancelled_locally}


async def _background_run(session: Session, holder_id: str) -> Run | None:
    """The task-backed run holding ``session``'s slot under its own pk, which ``holder_id`` names; ``None`` for a chat
    turn, which holds it under its AG-UI run id."""
    try:
        run_pk = uuid.UUID(holder_id)
    except ValueError:
        return None
    return await Run.objects.filter(pk=run_pk, session=session, task_result__isnull=False).afirst()


class SentMessage(Schema):
    """A message its session has. ``queued`` is set when it waits, or waited, for the session's next run."""

    queued: QueuedMessage | None = None


@chat_router.get("/sent-message", response=SentMessage, exclude_none=True, url_name="chat_sent_message")
async def sent_message(
    request: HttpRequest, thread_id: str, message_id: Annotated[str, StringConstraints(min_length=1)]
):
    """What became of a message whose ``POST /completions`` got no answer: 404 while its session does not have it."""
    session = Session.objects.by_owner(request.auth).filter(thread_id=thread_id)  # ty: ignore[missing-attribute]
    source_key = kinds.SourceKey.chat(message_id)
    event = await InboxEvent.objects.filter(session__in=session, source_key=source_key).afirst()
    if event is not None:
        return {"queued": QueuedMessage.holding(event)}
    if await Run.objects.filter(session__in=session, message_id=message_id).aexists():
        return {}
    raise HttpError(404, "Message not found")


@chat_router.get("/spend", url_name="chat_session_spend")
async def session_spend(request: HttpRequest, thread_id: str):
    """Settled spend for the composer's usage panel.

    The client refreshes this at the *stream's end* — strictly after ``finalize_chat_run``
    persisted the turn (the end sentinel is published by the runner's ``finally`` once the
    generator, finalize included, completed) — never on RUN_FINISHED, which races the write.
    """
    user = request.auth  # ty: ignore[missing-attribute]

    def _load():
        # ``visible_to`` resolves platform identity at query-build time (sync only).
        session = Session.objects.visible_to(user).filter(thread_id=thread_id).first()
        return build_session_spend(session.runs.all()) if session else None

    spend = await sync_to_async(_load)()
    if spend is None:
        raise HttpError(404, "Thread not found")
    return spend


@chat_router.get("/environment", url_name="chat_auto_environment")
async def auto_environment(request: HttpRequest, repo: str):
    """The environment "Auto" picks for ``repo`` on a new chat's first turn; ``{}`` when none."""
    user = request.auth  # ty: ignore[missing-attribute]
    if not await sync_to_async(can_view)(user, repo):
        raise HttpError(404, "Repository not found")
    env = await resolve_env_for_run(user=user, repo_id=repo)
    return _env_payload(env) if env else {}
