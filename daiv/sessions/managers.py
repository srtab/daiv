from __future__ import annotations

import asyncio
from datetime import timedelta
from typing import TYPE_CHECKING, Any, Self

from django.core.files.base import ContentFile
from django.db import close_old_connections, models, transaction  # noqa: TID251
from django.db.models.functions import Coalesce
from django.tasks import TaskResultStatus
from django.utils import timezone

from asgiref.sync import sync_to_async
from django_tasks_db.models import DBTaskResult

from core import ui_events
from core.constants import CANCELLED_BY_COORDINATOR_MESSAGE
from sessions.artifacts import delete_stored_file
from sessions.live.notify import publish_session_changed, session_changed
from sessions.signal_defs import run_ended, run_finished

if TYPE_CHECKING:
    from datetime import date, datetime

    from accounts.models import User
    from sessions.models import MergeRequestOwnership, Run, RunArtifact, Session, ToolResultMedia

RECENT_MODELS_SESSIONS = 200


def _viewable_repo_ids(user: User) -> models.QuerySet:
    """The repositories ``user`` can read, as a subquery; resolving their platform identity reads the DB once."""
    # Local import: keep this module from pulling codebase.authorization
    # (and its codebase.* / allauth graph) in at app-load time.
    from codebase.authorization import viewable_repo_ids_subquery

    return viewable_repo_ids_subquery(user)


def _readable_repos_q(viewable: models.QuerySet, session_ref: str) -> models.Q:
    """Rows on a repository in ``viewable`` whose session (``session_ref``) has no extra repository outside it."""
    from sessions.models import SessionRepository

    unreadable_extra = models.Exists(
        SessionRepository.objects.filter(session=models.OuterRef(session_ref)).exclude(repo_id__in=viewable)
    )
    return models.Q(repo_id__in=viewable) & ~unreadable_extra  # ty: ignore[invalid-explicit-return]


def _reads_fetched_submodules_q(viewable: models.QuerySet, session_ref: str) -> models.Q:
    """Rows whose session (``session_ref``) fetched no submodule outside ``viewable``, whoever owns it (SC-008)."""
    from sessions.models import SessionSubmodule

    unreadable = SessionSubmodule.objects.filter(session=models.OuterRef(session_ref)).exclude(repo_id__in=viewable)
    return ~models.Exists(unreadable)  # ty: ignore[invalid-explicit-return]


def _subscriber_q(user: User) -> models.Q:
    """Sessions of a service account whose list subscribes ``user`` to their main repository, while ``user`` writes
    every repository of the session and reads every submodule it fetched; an admin, who writes
    everywhere, needs only the subscription. Builds with no DB read."""
    from codebase.authorization import lazy_repo_ids
    from codebase.base import RepoAccessLevel
    from codebase.models import ServiceAccountRepository

    subscribed = models.Q(
        models.Exists(
            ServiceAccountRepository.objects.on_platform().filter(
                service_account=models.OuterRef("user"), repo_id=models.OuterRef("repo_id"), subscribers=user
            )
        )
    )
    if user.is_admin:
        return subscribed
    return (
        subscribed
        & _readable_repos_q(lazy_repo_ids(user, min_level=RepoAccessLevel.WRITE), "pk")
        & _reads_fetched_submodules_q(lazy_repo_ids(user, min_level=RepoAccessLevel.READ), "pk")
    )


_NEWEST_FIRST = ("-created_at", "-id")


def _started_by_q(user: User) -> models.Q:
    """Rows ``user`` started: as themselves, or through a git platform account they signed in with, matched by its id
    and never by its username, which another person may share."""
    from allauth.socialaccount.models import SocialAccount

    linked = SocialAccount.objects.filter(
        user=user, provider=models.OuterRef("external_provider"), uid=models.OuterRef("external_uid")
    )
    return models.Q(user=user) | models.Exists(linked)  # ty: ignore[invalid-explicit-return]


def _run_owner_q(user: User) -> models.Q:
    """Rows of a run ``user`` owns: started it, or subscribe to its session's schedule."""
    return _started_by_q(user) | models.Q(session__scheduled_job__in=user.subscribed_schedules.values("pk"))  # ty: ignore[missing-attribute]


RUN_SPEND = models.Q(task="")


def _session_runs_newest_first(session: models.OuterRef) -> models.QuerySet[Run]:
    from sessions.models import Run

    return Run.objects.filter(session=session).order_by(*_NEWEST_FIRST)


class SessionQuerySet(models.QuerySet["Session"]):
    def _owner_q(self, user: User) -> models.Q:
        """Ownership predicate shared by ``owned_by``/``visible_to``.

        A user owns a session when they own the session row, started it through a git
        platform account they linked, subscribe to its schedule, or started any of its runs
        either way. The run-level match preserves per-actor visibility on shared threads (webhook
        threads and sessions no user owns), and only there: a person whose mention the inbox ran in
        another person's session does not own it.
        """
        from sessions.models import Run, SessionOrigin

        run_match = Run.objects.started_by(user).filter(session=models.OuterRef("pk"))
        shared = models.Q(user__isnull=True) | models.Q(origin__in=SessionOrigin.webhooks())
        return (
            _started_by_q(user)
            | models.Q(scheduled_job__in=user.subscribed_schedules.values("pk"))  # ty: ignore[missing-attribute]
            | (shared & models.Exists(run_match))  # ty: ignore[invalid-explicit-return]
        )

    def owned_by(self, user: User, *, subscribes: bool = True) -> models.QuerySet[Session]:
        """Sessions the user owns, admins included: the session list's "Mine" scope and the app sidebar's list.

        Unlike :meth:`by_owner` this is a view filter, not a visibility boundary, so an admin's
        "Mine" is their own sessions, and the service accounts' they subscribe to, rather than
        everything they may see. Beyond ``_owner_q``, a service account's session is owned by the
        subscribers of its main repository who write every repository of it and read every submodule
        it fetched (``_subscriber_q``); ``visible_to`` needs no such branch, since its readers see
        those sessions already. A service account owns only the sessions whose row it owns, as in
        ``visible_to``. Builds with no DB read. ``subscribes=False`` leaves the subscriber branch out, for a
        caller that knows ``user`` subscribes to no service account's repository.
        """
        if user.is_service_account:
            return self.filter(user=user)
        owned = self._owner_q(user)
        return self.filter(owned | _subscriber_q(user) if subscribes else owned)

    def by_owner(self, user: User) -> models.QuerySet[Session]:
        """Sessions the user owns (ownership only), or every session for an admin.

        This is the boundary for continuing a session: chat, Stop, Retry and ``thread_id``
        jobs. A write subscriber of a service account's session passes it only while they write
        every repository and read every fetched submodule of it. It builds with no DB read, so
        it is safe to construct inside async query chains
        (``await ...by_owner(user).aexists()``). Use :meth:`visible_to` for the broader
        "can view" surface that also includes repo-read access.
        """
        if user.is_admin:
            return self.all()
        return self.owned_by(user)

    def recent_agent_models(self, user: User) -> list[str]:
        """The models of the newest sessions ``user`` started, newest first, each once. Reads a bounded number of
        sessions, and takes the models from them in Python, so it stays on ``session_user_active_idx``."""
        newest = self.filter(user=user).order_by("-last_active_at").values_list("agent_model", flat=True)
        return list(dict.fromkeys(filter(None, newest[:RECENT_MODELS_SESSIONS])))

    def visible_to(self, user: User) -> models.QuerySet[Session]:
        """Sessions the user may view: ownership OR a repository they can currently read, and never one that fetched a
        submodule they can't read. A service account sees only the sessions whose row it owns, whole, whatever they
        fetched; never a shared thread it merely ran in.

        Adds sessions that ran on a repo with a fresh ``RepositoryAccess`` row to the
        ownership set. SYNC ONLY — resolving the caller's platform identity does a DB read
        at query-build time, so wrap in ``sync_to_async`` when used from an async view.
        """
        if user.is_service_account:
            return self.filter(user=user)
        if user.is_admin:
            return self.all()
        viewable = _viewable_repo_ids(user)
        return self.filter(
            (self._owner_q(user) | _readable_repos_q(viewable, "pk")) & _reads_fetched_submodules_q(viewable, "pk")
        )

    def on_merge_request(self, iid: int, *, repo_id: str | None = None) -> models.QuerySet[Session]:
        """Sessions that worked on merge request ``iid`` of ``repo_id``, or of any repository when ``None``: carry its
        IID (on their main repository, another of theirs or a submodule they published), ran on it, or own it.

        MR-scope sessions carry the IID from the webhook; an issue-scope session only learns it when its run backfills
        at completion. Subqueries rather than joins keep this one row per session, so ``with_session_status``'s per-row
        subquery is not multiplied.
        """
        from sessions.models import MergeRequestOwnership, Run, SessionRepository, SessionSubmodule

        on_it = {"merge_request_iid": iid} if repo_id is None else {"repo_id": repo_id, "merge_request_iid": iid}
        return self.filter(
            models.Q(**on_it)
            | models.Q(pk__in=SessionRepository.objects.filter(**on_it).values("session_id"))
            | models.Q(pk__in=SessionSubmodule.objects.filter(**on_it).values("session_id"))
            | models.Q(pk__in=Run.objects.filter(**on_it).values("session_id"))
            | models.Q(pk__in=MergeRequestOwnership.objects.filter(**on_it).values("session_id"))
        )

    def without_open_merge_request(self) -> models.QuerySet[Session]:
        """Exclude sessions that own an open merge request."""
        from sessions.models import MergeRequestOwnership

        return self.exclude(models.Exists(MergeRequestOwnership.objects.open().filter(session=models.OuterRef("pk"))))

    def without_live_work(self) -> models.QuerySet[Session]:
        """Exclude sessions that own an open merge request, have an unfinished run, a waking inbox event or a
        submodule whose merge DAIV hasn't settled yet, or delegated a leg that owns an open merge request or has an
        unfinished run."""
        from sessions.models import EventState, InboxEvent, MergeRequestOwnership, Run, RunStatus, SessionSubmodule

        unfinished = Run.objects.exclude(status__in=RunStatus.terminal())
        waking = InboxEvent.objects.filter(session=models.OuterRef("pk"), state=EventState.PENDING, wake=True)
        merge_pending = SessionSubmodule.objects.filter(session=models.OuterRef("pk"), merge_pending=True)
        return self.without_open_merge_request().exclude(
            models.Exists(MergeRequestOwnership.objects.open().filter(session__parent=models.OuterRef("pk")))
            | models.Exists(unfinished.filter(session=models.OuterRef("pk")))
            | models.Exists(unfinished.filter(session__parent=models.OuterRef("pk")))
            | models.Exists(waking)
            | models.Exists(merge_pending)
        )

    def without_watch_placeholders(self) -> models.QuerySet[Session]:
        """Exclude the MR threads a CI watch created that no run has used yet."""
        from sessions.models import Run, Session, SessionOrigin

        has_run = models.Exists(Run.objects.filter(session=models.OuterRef("pk")))
        # From the pipeline side: a run test on every listed session makes Postgres hash the whole runs table.
        placeholders = Session.objects.filter(origin=SessionOrigin.PIPELINE_WEBHOOK).exclude(has_run)
        return self.exclude(pk__in=placeholders.values("pk"))

    def listed_for(
        self, user: User, *, mine: bool = False, archived: bool | None = False, subscribes: bool = True
    ) -> models.QuerySet[Session]:
        """The rows the session list shows ``user`` before any filter: their own when ``mine``, else all visible.

        ``archived`` swaps in the archived sessions, which every other list leaves out; ``None`` lists both.
        ``subscribes`` is :meth:`owned_by`'s, for ``mine``.
        """
        sessions = self.owned_by(user, subscribes=subscribes) if mine else self.visible_to(user)
        if archived is not None:
            sessions = sessions.filter(archived_at__isnull=not archived)
        return sessions.without_watch_placeholders().with_session_status()  # ty: ignore[missing-attribute]

    def archived(self) -> models.QuerySet[Session]:
        return self.filter(archived_at__isnull=False)

    def with_run_spend(self, start: date | None = None, end: date | None = None) -> models.QuerySet[Session]:
        """Annotate ``run_spend``: the priced cost of the session's runs, from local midnight of ``start`` to the end
        of ``end`` when given; None when nothing was priced. Background spend is not counted, as on the session page.
        ``run_spend_floor`` says some of those tokens have no price, so the cost is a floor.
        """
        from sessions.models import SpendRecord

        records = SpendRecord.objects.filter(session=models.OuterRef("pk")).run_spend().between(start, end)
        total = records.order_by().values("session").annotate(total=models.Sum("cost_usd")).values("total")
        return self.annotate(
            run_spend=models.Subquery(total), run_spend_floor=models.Exists(records.filter(unpriced_tokens__gt=0))
        )

    def with_session_status(self) -> models.QuerySet[Session]:
        """Annotate ``session_status``: the ``SessionStatus`` the newest run gives the session, NULL without one."""
        latest = _session_runs_newest_first(models.OuterRef("pk")).with_session_status()  # ty: ignore[missing-attribute]
        return self.annotate(session_status=models.Subquery(latest.values("session_status")[:1]))

    def with_status_rank(self) -> models.QuerySet[Session]:
        """Annotate ``status_rank``: where ``session_status`` falls in ``SessionStatus.attention_order()``, sessions
        with no run last. Needs ``with_session_status()``."""
        from sessions.models import SessionStatus

        order = SessionStatus.attention_order()
        whens = [models.When(session_status=status, then=models.Value(rank)) for rank, status in enumerate(order)]
        return self.annotate(
            status_rank=models.Case(*whens, default=models.Value(len(order)), output_field=models.IntegerField())
        )

    def with_row_runs(self) -> models.QuerySet[Session]:
        """What a session row reads: ``latest_runs``, a list holding the newest run with only the columns the row
        reads, and :meth:`with_linked_merge_request`.

        Add a field here if ``sessions/_session_row.html`` starts reading it, or it becomes a deferred-field N+1.
        """
        from sessions.models import Run

        newest = (
            Run.objects
            .only("id", "session_id", "agent_model", "created_at")
            .with_session_status()
            .order_by(*_NEWEST_FIRST)
        )
        return (
            self
            .select_related("user", "scheduled_job")
            .prefetch_related(models.Prefetch("runs", queryset=newest[:1], to_attr="latest_runs"))
            .with_linked_merge_request()
        )

    def with_linked_merge_request(self) -> models.QuerySet[Session]:
        """Annotate the merge request a session row links: ``linked_mr_iid``, the one the session is scoped to, else
        the newest one its runs recorded; ``linked_mr_url``, from the newest run of that iid that published one."""
        runs = _session_runs_newest_first(models.OuterRef("pk"))
        newest_iid = runs.filter(merge_request_iid__isnull=False).values("merge_request_iid")[:1]
        url = runs.filter(merge_request_iid=models.OuterRef("linked_mr_iid")).exclude(merge_request_web_url="")
        return self.annotate(linked_mr_iid=Coalesce("merge_request_iid", models.Subquery(newest_iid))).annotate(
            linked_mr_url=models.Subquery(url.values("merge_request_web_url")[:1])
        )


# ``by_owner``/``visible_to``/``with_session_status`` live on the QuerySet so they chain
# (``Session.objects.visible_to(user).with_session_status()``); the manager re-exports
# them for the bare ``Session.objects.by_owner(...)`` call sites.
class SessionManager(models.Manager.from_queryset(SessionQuerySet)):  # ty: ignore[unsupported-base]
    pass


class MergeRequestOwnershipQuerySet(models.QuerySet["MergeRequestOwnership"]):
    def open(self) -> models.QuerySet[MergeRequestOwnership]:
        return self.filter(closed_at__isnull=True)

    def is_merged_branch(self, repo_id: str, branch: str, *, merge_request_iid: int | None) -> bool:
        """Whether ``branch`` of ``repo_id`` was merged: by the newest merge request DAIV published from it, since a
        branch can open another after one merged, else by ``merge_request_iid``, the session's there, which no session
        owns when DAIV pushed nothing to it. SYNC ONLY."""
        from sessions.models import ArchivedMerge

        published = self.filter(repo_id=repo_id, source_branch=branch).order_by("-merge_request_iid")
        merged = published.values_list("merged", flat=True).first()
        if merged is not None or merge_request_iid is None:
            return bool(merged)
        return ArchivedMerge.objects.filter(repo_id=repo_id, merge_request_iid=merge_request_iid).exists()

    async def ais_merged_branch(self, repo_id: str, branch: str, *, merge_request_iid: int | None) -> bool:
        return await sync_to_async(self.is_merged_branch)(repo_id, branch, merge_request_iid=merge_request_iid)


class MergeRequestOwnershipManager(models.Manager.from_queryset(MergeRequestOwnershipQuerySet)):  # ty: ignore[unsupported-base]
    pass


class RunQuerySet(models.QuerySet["Run"]):
    def started_by(self, user: User) -> models.QuerySet[Run]:
        """Runs the user started, as themselves or through a git platform account they linked; not those of a schedule
        they subscribe to."""
        return self.filter(_started_by_q(user))

    @staticmethod
    def failed_q() -> models.Q:
        """Runs that failed on their own, rather than because someone stopped them (``cancel_requested_at``) or they
        never ran, as their merge request had merged or closed or their session was archived."""
        from sessions.inbox.merge_request_jobs import NEVER_RAN_MESSAGES
        from sessions.models import RunStatus

        return models.Q(status=RunStatus.FAILED, cancel_requested_at__isnull=True) & ~models.Q(
            error_message__in=NEVER_RAN_MESSAGES
        )

    def with_session_status(self) -> models.QuerySet[Run]:
        """Annotate ``session_status``: the ``SessionStatus`` each run gives its session while it is the newest."""
        from sessions.models import RunStatus, SessionStatus

        stopped = models.When(
            models.Q(status=RunStatus.FAILED) & ~self.failed_q(), then=models.Value(SessionStatus.STOPPED)
        )
        return self.annotate(
            session_status=models.Case(stopped, default=models.F("status"), output_field=models.CharField())
        )

    def that_pushed(self) -> models.QuerySet[Run]:
        """Runs that pushed a commit, to their main repository or to another of their session's repositories."""
        return self.exclude(pushed_sha="", sibling_pushed_shas=[])

    def that_published(self) -> models.QuerySet[Run]:
        """Runs that published a merge request on their session's main repository, newest first."""
        return self.filter(repo_id=models.F("session__repo_id"), merge_request_iid__isnull=False).order_by(
            *_NEWEST_FIRST
        )

    def delegated_by(self, thread_id: str) -> models.QuerySet[Run]:
        """The delegated runs of the legs the session ``thread_id`` delegated: their first runs and leg follow-ups'."""
        from sessions.models import SessionOrigin

        return self.filter(trigger_type=SessionOrigin.DELEGATED_JOB, session__parent_id=thread_id)

    def delegated(self) -> models.QuerySet[Run]:
        """Delegated runs, oldest first: a leg's first run and its leg follow-ups' runs."""
        from sessions.models import SessionOrigin

        return self.filter(trigger_type=SessionOrigin.DELEGATED_JOB).order_by("created_at", "id")

    def with_leg_follow_up(self) -> models.QuerySet[Run]:
        """Annotate ``is_leg_follow_up``: the run is a leg follow-up's, whose ``leg_follow_up`` event links to it."""
        from sessions.models import EventKind, InboxEvent

        follow_up = InboxEvent.objects.filter(kind=EventKind.LEG_FOLLOW_UP, run=models.OuterRef("pk"))
        return self.annotate(is_leg_follow_up=models.Exists(follow_up))

    def service_account_questions(self) -> models.QuerySet[Run]:
        """Service accounts' runs that wait for an answer, newest first."""
        from accounts.models import User
        from sessions.models import RunStatus

        return self.filter(status=RunStatus.WAITING_INPUT, user__in=User.objects.service_accounts()).order_by(
            *_NEWEST_FIRST
        )

    def with_daiv_started(self) -> models.QuerySet[Run]:
        """Annotate ``daiv_started``: DAIV started the run itself, as a CI fix, a delegation resume or a coordinator's
        leg follow-up. A leg's first delegated run is not one."""
        from sessions.models import SessionOrigin

        started = models.Q(trigger_type__in=SessionOrigin.daiv_authored()) | models.Q(
            is_leg_follow_up=True, trigger_type=SessionOrigin.DELEGATED_JOB
        )
        return self.with_leg_follow_up().annotate(
            daiv_started=models.ExpressionWrapper(started, output_field=models.BooleanField())
        )

    def latest_in_session(self) -> models.QuerySet[Run]:
        """Each session's newest run, whoever started it: the run ``with_session_status`` reads the status of."""
        newest = _session_runs_newest_first(models.OuterRef("session")).values("pk")[:1]
        return self.filter(pk=models.Subquery(newest))

    def with_retried(self, user: User) -> models.QuerySet[Run]:
        """Annotate ``retried``: a later run in another session took the run up again.

        That is a later run of the same schedule, or a later prompt-driven run on the same repository with the same
        prompt, started by ``user`` or, for a service account's run, by that service account.
        """
        from accounts.models import User
        from sessions.models import SessionOrigin

        later = models.Q(created_at__gt=models.OuterRef("created_at")) & ~models.Q(session=models.OuterRef("session"))
        rerun = self.model.objects.filter(later, session__scheduled_job=models.OuterRef("session__scheduled_job"))
        same_prompt = (
            self.model.objects
            .filter(later, trigger_type__in=SessionOrigin.prompt_driven())
            .filter(repo_id=models.OuterRef("repo_id"), prompt=models.OuterRef("prompt"))
            .exclude(prompt="")
        )
        by_the_account = models.Q(user=models.OuterRef("user"), user__in=User.objects.service_accounts())
        retry = same_prompt.filter(_started_by_q(user) | by_the_account)
        return self.annotate(retried=models.Exists(rerun) | models.Exists(retry))

    def ended_by_session_owner(self, session: Any = None, owner: Any = None) -> models.QuerySet[Run]:
        """The ended runs of ``session`` that its ``owner`` started, newest first. Without them, both come from an outer
        ``Session`` row, for a ``Subquery``.

        The first is a service-account session's audience run: an unended run has no audience yet.
        """
        from sessions.models import RunStatus

        if session is None:
            session, owner = models.OuterRef("pk"), models.OuterRef("user")
        return self.filter(session=session, user=owner, status__in=RunStatus.terminal()).order_by(*_NEWEST_FIRST)


class RunManager(models.Manager.from_queryset(RunQuerySet)):  # ty: ignore[unsupported-base]
    def visible_to(self, user: User) -> models.QuerySet[Run]:
        """Runs the user may view: ownership OR a repository they can currently read, and never one of a session that
        fetched a submodule they can't read. A service account sees only the runs it started.

        SYNC ONLY (resolves platform identity via a DB read at build time); wrap in
        ``sync_to_async`` when used from an async view.
        """
        if user.is_service_account:
            return self.started_by(user)
        if user.is_admin:
            return self.all()
        viewable = _viewable_repo_ids(user)
        return self.filter(
            (_run_owner_q(user) | _readable_repos_q(viewable, "session_id"))
            & _reads_fetched_submodules_q(viewable, "session_id")
        )

    def by_batch(self, batch_id) -> models.QuerySet[Run]:
        return self.filter(batch_id=batch_id)

    def finish(
        self,
        run: Run,
        status: str,
        *,
        where: models.Q | None = None,
        skip_dispatch: bool = False,
        never_started: bool = False,
        **fields: Any,
    ) -> bool:
        """Write the terminal ``status`` and ``fields`` onto ``run``'s row; the one writer of a run's end.

        The write is one guarded ``UPDATE``: it lands only while the row is not terminal yet and matches ``where``,
        so a finish never overwrites one that got there first. Returns whether this call finished the run. When it
        did, ``run`` takes the written values, the nav badge is refreshed once the write commits, ``run_ended`` goes
        out, and ``run_finished`` follows unless ``run`` is a chat run, which the classification, memory and dispatch
        receivers must not see.
        """
        _require_terminal(status)
        if not self._unfinished(run, where).update(status=status, **fields):
            return False
        self._apply(run, status, fields)
        self._announce_status_moved(run, needs_you=True)
        self._emit_run_finished(run, skip_dispatch=skip_dispatch, never_started=never_started)
        return True

    async def afinish(
        self,
        run: Run,
        status: str,
        *,
        where: models.Q | None = None,
        skip_dispatch: bool = False,
        never_started: bool = False,
        **fields: Any,
    ) -> bool:
        """:meth:`finish` for async callers, from any event loop.

        The badge refresh and the receivers run in a worker thread: the receivers do synchronous ORM work, and the
        shared async Redis client is bound to the loop that first used it, and an ``async_to_sync`` caller runs on a
        fresh one.
        """
        _require_terminal(status)
        if not await self._unfinished(run, where).aupdate(status=status, **fields):
            return False
        self._apply(run, status, fields)
        await asyncio.to_thread(self._announce_finished, run, skip_dispatch=skip_dispatch, never_started=never_started)
        return True

    def cancel(self, run: Run, *, message: str = CANCELLED_BY_COORDINATOR_MESSAGE) -> bool:
        """Ask an unfinished ``run`` to stop, and return whether this call did; ``run`` is left with its row's status.

        A run that is not RUNNING finishes FAILED here as ``never_started``, with ``message`` (who stopped it), and its
        task fails too unless a worker claimed it. A task running the run stops at its next
        :meth:`acancel_requested` check, before the agent if it has not reached it, and a RUNNING run finishes as that
        task does: with what it recorded, or SUCCESSFUL if it finished first. A RUNNING run whose worker is gone has no
        task left to check, so it finishes FAILED here with its task, on a repeated call too
        (:meth:`_finish_dead_holder`).
        """
        from sessions.executor.lock import RunStoppedError
        from sessions.models import RunStatus

        now = timezone.now()
        if not self._unfinished(run).filter(cancel_requested_at__isnull=True).update(cancel_requested_at=now):
            run.refresh_from_db(fields=["status", "cancel_requested_at"])
            return self._finish_dead_holder(run, message=message, now=now)
        run.cancel_requested_at = now
        finished = self.finish(
            run,
            RunStatus.FAILED,
            where=~models.Q(status=RunStatus.RUNNING),
            never_started=True,
            error_message=message,
            finished_at=now,
            started_at=run.started_at or now,
        )
        if not finished:
            if self._finish_dead_holder(run, message=message, now=now):
                return True
            session_changed(run.session_id)
            run.refresh_from_db(fields=["status"])
            return run.status not in RunStatus.terminal()
        fail_tasks(
            DBTaskResult.objects.filter(run=run, status=TaskResultStatus.READY),
            error=RunStoppedError,
            message=message,
            now=now,
        )
        return True

    def _finish_dead_holder(self, run: Run, *, message: str, now: datetime) -> bool:
        """:meth:`finish_dead` ``run`` with ``message`` if it is a task-backed RUNNING run holding its session's slot
        under its pk whose heartbeat has been silent for ``TASK_HOLDER_DEAD_AFTER`` and whose worker is no longer alive
        (:mod:`core.worker_liveness`): its worker was killed and nothing will read the stop request. A live worker
        whose run cannot heartbeat still reads it. Returns whether this call finished it.
        """
        from core import worker_liveness
        from sessions.executor.lock import TASK_HOLDER_DEAD_AFTER, RunStoppedError
        from sessions.models import RunStatus, Session

        silent = Session.objects.filter(active_run_id=str(run.pk), last_active_at__lt=now - TASK_HOLDER_DEAD_AFTER)
        dead = models.Q(status=RunStatus.RUNNING, task_result__isnull=False, session_id__in=silent.values("pk"))
        worker_ids = self.filter(dead, pk=run.pk).values_list("task_result__worker_ids", flat=True).first()
        if worker_ids is None or worker_liveness.claimant_alive(worker_ids):
            return False
        return self.finish_dead(run, where=dead, error=RunStoppedError, message=message, now=now)

    def finish_dead(
        self, run: Run, *, where: models.Q, error: type[BaseException], message: str, now: datetime
    ) -> bool:
        """Finish ``run`` FAILED with ``message`` under ``where`` because its worker died, and fail its task with
        ``error`` too, which no worker will end: the DBTaskResult sync would report it RUNNING for good, and a RUNNING
        dedup task (``webhooks.tasks``) stands in for any repeat of its trigger. The task fails only while it is still
        RUNNING, so an outcome its worker wrote meanwhile stands; one left RUNNING by a crash between the two writes is
        failed by ``sync_stuck_runs``. Returns whether this call finished the run.
        """
        from sessions.models import RunStatus

        if not self.finish(run, RunStatus.FAILED, where=where, error_message=message, finished_at=now):
            return False
        fail_tasks(
            DBTaskResult.objects.filter(run=run, status=TaskResultStatus.RUNNING), error=error, message=message, now=now
        )
        return True

    async def acancel_requested(self, run_id: str) -> bool:
        """Whether :meth:`cancel` asked the run ``run_id`` to stop."""
        return await self.filter(pk=run_id, cancel_requested_at__isnull=False).aexists()

    def update_unfinished(self, run: Run, **fields: Any) -> bool:
        """Write a non-terminal change onto ``run``'s row unless the run has finished, so a stale sync never reopens it.

        Returns whether the write landed. When it moved the status, the nav badge is refreshed once it commits.
        """
        from sessions.models import RunStatus

        if fields.get("status") in RunStatus.terminal():
            raise ValueError(f"{fields['status']!r} is a terminal run status; finish the run instead")
        if not self._unfinished(run).update(**fields):
            return False
        if "status" in fields:
            self._announce_status_moved(run)
        return True

    @staticmethod
    def _announce_status_moved(run: Run, *, needs_you: bool = False) -> None:
        """Refresh the nav badge and poke ``run``'s session page once the status write commits; ``needs_you`` for a
        finish, as the moves a sync writes (READY to RUNNING) leave Needs you as it was."""
        transaction.on_commit(ui_events.publisher.runs_changed)
        session_changed(run.session_id, needs_you=needs_you)

    def _announce_finished(self, run: Run, **flags: bool) -> None:
        try:
            ui_events.publisher.runs_changed()
            publish_session_changed(run.session_id, needs_you=True)
            self._emit_run_finished(run, **flags)
        finally:
            # Runs in an executor thread no request lifecycle closes, so its pooled connection would be held forever.
            close_old_connections()

    def _unfinished(self, run: Run, where: models.Q | None = None) -> models.QuerySet[Run]:
        from sessions.models import RunStatus

        rows = self.filter(pk=run.pk).exclude(status__in=RunStatus.terminal())
        return rows if where is None else rows.filter(where)

    @staticmethod
    def _apply(run: Run, status: str, fields: dict[str, Any]) -> None:
        run.status = status
        for name, value in fields.items():
            setattr(run, name, value)

    @staticmethod
    def _emit_run_finished(run: Run, **flags: bool) -> None:
        from sessions.models import SessionOrigin

        run_ended.send_robust(sender=type(run), run=run, **flags)
        if run.trigger_type == SessionOrigin.CHAT:
            return
        run_finished.send_robust(sender=type(run), run=run, **flags)


def fail_tasks(tasks: models.QuerySet[DBTaskResult], *, error: type[BaseException], message: str, now: datetime) -> int:
    """Fail ``tasks`` with ``error`` and ``message`` in place of a worker; a worker that finishes one later overwrites
    it. Returns how many were failed."""
    return tasks.update(
        status=TaskResultStatus.FAILED,
        finished_at=now,
        exception_class_path=f"{error.__module__}.{error.__qualname__}",
        traceback=message,
    )


def _require_terminal(status: str) -> None:
    from sessions.models import RunStatus

    if status not in RunStatus.terminal():
        raise ValueError(f"{status!r} is not a terminal run status")


class SpendRecordQuerySet(models.QuerySet["SpendRecord"]):  # ty: ignore[unresolved-reference]
    def visible_to(self, user: User) -> Self:
        """Records the user may see: everything for admins, only its own for a service account, else the rule
        ``RunManager.visible_to`` applies to runs.

        A record with no session passes on its repository alone, and one with neither on its person alone.
        SYNC ONLY, like the run rule; wrap in ``sync_to_async`` when used from async code.
        """
        if user.is_service_account:
            return self.started_by(user)
        if user.is_admin:
            return self.all()
        viewable = _viewable_repo_ids(user)
        return self.filter(
            _run_owner_q(user)
            | (_readable_repos_q(viewable, "session_id") & _reads_fetched_submodules_q(viewable, "session_id"))
        )

    def started_by(self, user: User) -> Self:
        return self.filter(_started_by_q(user))

    def for_scope(self, user: User, scope: str) -> Self:
        """The records ``user`` may see; under ``scope="mine"`` only those they started. SYNC ONLY."""
        from sessions.filters import SCOPE_MINE

        records = self.visible_to(user)
        return records.started_by(user) if scope == SCOPE_MINE else records

    def between(self, start: date | None, end: date | None) -> Self:
        """Records from local midnight of ``start`` to the end of ``end``; a None bound is left open."""
        from sessions.filters import local_midnight

        records = self
        if start is not None:
            records = records.filter(occurred_at__gte=local_midnight(start))
        if end is not None:
            records = records.filter(occurred_at__lt=local_midnight(end + timedelta(days=1)))
        return records

    def in_window(self, window: Any) -> Self:
        """Records counted in ``window``, an Insights ``Window`` or the ``Weeks`` of its **Impact** view."""
        return self.filter(window.date_q("occurred_at"))

    def run_spend(self) -> Self:
        return self.filter(RUN_SPEND)


class SpendRecordManager(models.Manager.from_queryset(SpendRecordQuerySet)):  # ty: ignore[unsupported-base]
    pass


class RunFileManager[T: (RunArtifact, ToolResultMedia)](models.Manager[T]):
    """Files a run keeps for people to open: a published artifact, or an image or file a tool result carried."""

    def visible_to(self, user: User) -> models.QuerySet[T]:
        """Rows of the sessions the user may view, whose page shows every run's transcript; a service account's own
        sessions only, through ``Session.visible_to``. SYNC ONLY."""
        from sessions.models import Session

        if user.is_admin:
            return self.all()
        return self.filter(run__session__in=Session.objects.visible_to(user))

    def save_within_run_cap(self, row: T, name: str, content: bytes, *, per_run_max: int, error: Exception) -> None:
        """Save ``content`` as ``row``'s file and the row, unless its run already keeps ``per_run_max`` rows; then raise
        ``error`` and leave no file behind. SYNC ONLY."""
        from sessions.models import Run

        kept = self.filter(run_id=row.run_id)
        if kept.count() >= per_run_max:
            raise error
        try:
            row.file.save(name, ContentFile(content), save=False)
            with transaction.atomic():
                # Parallel tool calls in one model turn store concurrently; the lock serialises the budget check.
                Run.objects.select_for_update().only("pk").get(pk=row.run_id)
                if kept.count() >= per_run_max:
                    raise error
                row.save()
        except BaseException:
            delete_stored_file(row.file.storage, row.file.name or row.file.field.generate_filename(row, name))
            raise


class RunArtifactManager(RunFileManager["RunArtifact"]):
    pass


class ToolResultMediaManager(RunFileManager["ToolResultMedia"]):
    pass
