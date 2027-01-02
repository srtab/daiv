"""What the session page shows, built by one loader for both its render (``SessionDetailView``) and the turns endpoint
that keeps an open page current (``session_turns``), so the two cannot drift.

The session's revision (``core.ui_events``) is read before anything else, so a change that lands while the state is
built costs the page one extra fetch, never a missed one. The caller's ``Session`` row is re-read after it for the same
reason: a slot claim or release, a rename, or a follow-up job's references change only that row. A merge request the
checkpoint does not carry is looked up on the git platform on a render, and on a fetch only once nothing is in flight;
both read the answer cached per repository branch for an hour, which a merge request event on that branch clears. A
fetch while a run goes never calls the platform; it, like a lookup the platform failed, leaves ``merge_request`` out
rather than report none.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from asgiref.sync import sync_to_async

from automation.picker.display import display_model_name, display_thinking_level
from codebase.authorization import runnable_repo_ids
from codebase.conf import settings as codebase_settings
from codebase.models import RepositoryCatalog
from core.ui_events import aread_session_revision
from sessions.continuation import Continuation
from sessions.executor.lock import background_in_flight, live_run_for, session_activity
from sessions.header import build_session_header, delegations_for, retry_for
from sessions.hydration import ahydrate_thread
from sessions.inbox.timeline import Timeline
from sessions.models import Run, RunStatus, SessionOrigin
from sessions.multi_repo import aload_extra_repos, aload_submodules
from sessions.repo_state import aget_cached_mr_payload
from sessions.templatetags.session_tags import session_title
from sessions.transcript import (
    annotate_transcript,
    expired_run_turns,
    interleave_inbox_events,
    mark_run_openings,
    mark_skill_links,
)
from sessions.turns import build_turns
from sessions.up_next import up_next_payload

if TYPE_CHECKING:
    from accounts.models import User
    from sessions.executor.lock import LiveRun, SessionActivity
    from sessions.hydration import HydratedThread
    from sessions.models import Session, SessionRepository, SessionSubmodule

_HEADER_KEYS = ("latest_run", "run_count", "delegations", "ci", "watch", "up_next", "repositories", "references")
_ROW_FIELDS = [
    "active_run_id",
    "last_active_at",
    "title",
    "ref",
    "external_refs",
    "archived_at",
    "agent_model",
    "agent_thinking_level",
]


@dataclass(frozen=True)
class SessionState:
    """A session as ``user`` sees it on its page.

    ``runs`` are oldest first. ``live_run`` is the slot holder as the viewer sees it (``live_run_for``). ``header`` is
    :func:`~sessions.header.build_session_header` plus ``up_next`` and ``repositories``. ``expired_banner`` is whether
    the page says the session expired: no checkpoint or archive, nothing in flight, no failed run whose prompt or marker
    ``annotate_transcript`` recovers, and not a chat that is still empty, its first message refused or taken back.
    ``merge_request_known`` is false when the checkpoint has none and the platform was not asked or did not answer, so a
    ``None`` ``merge_request`` says nothing. ``continuation`` says whether the viewer can continue the session; only a
    render asks it, so a fetch doesn't pay for its queries.
    """

    revision: int
    turns: list[dict[str, Any]]
    runs: list[Run]
    activity: SessionActivity
    hydrated: HydratedThread
    merge_request: dict | None
    merge_request_known: bool
    thread_ref: str
    live_run: LiveRun | None
    header: dict[str, Any]
    can_act: bool
    continuation: Continuation
    expired_banner: bool


async def aload_session_state(session: Session, user: User, *, always_look_up_merge_request: bool) -> SessionState:
    """``session``'s :class:`SessionState` for ``user``; ``always_look_up_merge_request`` looks up a merge request
    the checkpoint lacks even while a run is in flight. Re-reads the fields of ``session`` that runs,
    renames and archiving change, so ``session`` comes back current."""
    revision = await aread_session_revision(session.thread_id)
    await session.arefresh_from_db(fields=_ROW_FIELDS)
    hydrated = await ahydrate_thread(session.thread_id)
    runs = [run async for run in Run.objects.filter(session=session).with_session_status().order_by("created_at")]
    activity = session_activity(session, runs)

    merge_request = hydrated.merge_request_payload
    look_up = always_look_up_merge_request or not activity.in_flight
    merge_request_known = look_up or merge_request is not None
    if merge_request is None and look_up and session.repo_id and session.ref:
        merge_request, merge_request_known = await aget_cached_mr_payload(session.repo_id, session.ref)

    annotated = annotate_transcript(
        build_turns(hydrated.messages, in_flight=activity.in_flight, thread_id=session.thread_id), runs, activity
    )
    unstarted = session.origin == SessionOrigin.CHAT and not runs and not session.has_outlived_checkpoint
    expired_banner = hydrated.expired and not activity.in_flight and not annotated and not unstarted
    extra_repositories = await aload_extra_repos(session.thread_id)
    published_submodules = [row for row in await aload_submodules(session.thread_id) if row.merge_request_iid]

    def finish() -> SessionState:
        # The pill is the working branch, as the live stream's ``_applyRepoState`` couples it to the merge request;
        # ``Session.ref`` lags it on any run that never synced back.
        thread_ref = session.branch_unless_left((merge_request or {}).get("working_branch") or session.ref)
        turns = interleave_inbox_events(
            annotated if hydrated.messages else annotated + expired_run_turns(runs, annotated),
            runs,
            Timeline(session.thread_id).events(),
        )
        mark_run_openings(turns, Timeline(session.thread_id).opening_events())
        mark_skill_links(turns, session.thread_id, user)
        repo_ids = [session.repo_id, *(r.repo_id for r in extra_repositories)]
        runnable = runnable_repo_ids(user, [*repo_ids, *(r.repo_id for r in published_submodules)])
        continuation = Continuation(session, user, repo_ids=repo_ids, runnable=runnable)
        delegations = delegations_for(turns, session, user)
        retry = retry_for(runs, turns, continuation)
        header = build_session_header(
            session, runs, retry=retry, user=user, delegations=delegations, merge_request=merge_request
        )
        header["up_next"] = up_next_payload(session, runs, user, activity)
        header["repositories"] = _repositories(
            session,
            runs,
            extra_repositories,
            published_submodules,
            merge_request=merge_request,
            ref=thread_ref,
            main_diff_stats=hydrated.diff_stats,
            runnable=runnable,
        )
        return SessionState(
            revision=revision,
            turns=turns,
            runs=runs,
            activity=activity,
            hydrated=hydrated,
            merge_request=merge_request,
            merge_request_known=merge_request_known,
            thread_ref=thread_ref,
            live_run=live_run_for(activity.live, session, user),
            header=header,
            can_act=session.repo_id in runnable,
            continuation=continuation,
            expired_banner=expired_banner,
        )

    return await sync_to_async(finish)()


def _repositories(
    session: Session,
    runs: list[Run],
    extra_repositories: list[SessionRepository],
    submodules: list[SessionSubmodule],
    *,
    merge_request: dict | None,
    ref: str,
    main_diff_stats: dict | None,
    runnable: set[str],
) -> dict:
    """SYNC ONLY: the session's ``rows``, the main repository first, then its extra repositories and ``submodules``,
    each with its branch, merge request, change size, the ``errors`` of its publish in the latest run once that
    finished, and whether the viewer may act on its merge request (``can_act``: run access to it and to the main
    repository, from ``runnable``); and ``ran``, whether the last finished run completed, since a failed one may have
    left work unpublished. A submodule's row has its ``submodule``, its ``path`` and the ``parent`` repository that
    records it, which other rows leave ``None``. The main row takes ``merge_request`` and ``ref`` when known, else what
    the database knows; the page lays the chat's live ones over it.

    A blank branch is the repository's default one, named when the catalog knows it. A change size that counts
    nothing is ``None``: a publish of a clean tree records zeros.
    """
    latest = runs[-1] if runs else None
    errors = latest.publish_errors if latest and latest.status in RunStatus.terminal() else []
    finished = next((r for r in reversed(runs) if r.status in RunStatus.terminal()), None)
    can_act = session.repo_id in runnable
    if merge_request:
        main_mr = {
            "mr_url": merge_request.get("url") or "",
            "mr_iid": merge_request.get("id"),
            "mr_title": merge_request.get("title") or "",
            "mr_draft": bool(merge_request.get("draft")),
        }
    else:
        run_url = next((r.merge_request_web_url for r in reversed(runs) if r.merge_request_web_url), "")
        main_mr = {"mr_url": run_url, "mr_iid": session.merge_request_iid, "mr_title": "", "mr_draft": False}
    rows: list[dict[str, Any]] = [
        {
            "repo_id": session.repo_id,
            "ref": ref,
            **main_mr,
            "diff_stats": _change_size(main_diff_stats),
            "can_act": can_act,
            "submodule": None,
        },
        *(
            {
                "repo_id": r.repo_id,
                "ref": r.ref,
                "mr_url": r.merge_request_web_url,
                "mr_iid": r.merge_request_iid,
                "mr_title": r.merge_request_title,
                "mr_draft": r.merge_request_draft,
                "diff_stats": _change_size(r.diff_stats),
                "can_act": can_act and r.repo_id in runnable,
                "submodule": None,
            }
            for r in extra_repositories
        ),
        *(
            {
                "repo_id": r.repo_id,
                "ref": r.ref,
                "mr_url": r.merge_request_web_url,
                "mr_iid": r.merge_request_iid,
                "mr_title": r.merge_request_title,
                "mr_draft": r.merge_request_draft,
                "diff_stats": _change_size(r.diff_stats),
                "can_act": can_act and r.repo_id in runnable,
                "submodule": {"path": r.path, "parent": r.parent_repo_id},
            }
            for r in submodules
        ),
    ]
    for row in rows:
        row["errors"] = [item["error"] for item in errors if item.get("repo_id") == row["repo_id"]]
    if unnamed := [row["repo_id"] for row in rows if not row["ref"]]:
        default_branches = dict(
            RepositoryCatalog.objects.filter(provider=codebase_settings.CLIENT.value, slug__in=unnamed).values_list(
                "slug", "default_branch"
            )
        )
        for row in rows:
            row["ref"] = row["ref"] or default_branches.get(row["repo_id"], "")
    return {"rows": rows, "ran": finished is not None and finished.status != RunStatus.FAILED}


def _change_size(diff_stats: dict | None) -> dict | None:
    if diff_stats and any(diff_stats.get(key) for key in ("lines_added", "lines_removed", "files_changed")):
        return diff_stats
    return None


def turns_payload(state: SessionState, session: Session) -> dict[str, Any]:
    """The turns endpoint's body: what an open page applies to stay current without a reload.

    ``expired`` is the hydration's own flag; ``expired_banner`` is whether a render would show the expired banner,
    which a page that shows it reloads to leave. ``merge_request`` is left out while it is not known, so a page keeps
    the one it has.
    """
    activity, live = state.activity, state.live_run
    payload = {
        "revision": state.revision,
        "turns": state.turns,
        "active": activity.in_flight,
        "background": background_in_flight(activity, state.runs),
        "waiting_since": activity.waiting_since.isoformat() if activity.waiting_since else None,
        "expired": state.hydrated.expired,
        "expired_banner": state.expired_banner,
        "live_run": {
            "id": live.id,
            "record_id": live.record_id,
            "stoppable": live.stoppable,
            "started_at": live.started_at.isoformat(),
        }
        if live
        else None,
        **{key: state.header[key] for key in _HEADER_KEYS},
        "diff_stats": state.hydrated.diff_stats,
        "context_usage": state.hydrated.context_usage,
        "thread_ref": state.thread_ref,
        "title": session_title(session),
        "agent_model": display_model_name(session.agent_model),
        "agent_thinking_level": display_thinking_level(session.agent_thinking_level),
        "archived": session.archived_at is not None,
    }
    if state.merge_request_known:
        payload["merge_request"] = state.merge_request
    return payload
