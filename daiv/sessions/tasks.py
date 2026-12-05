import logging

from django.core.management import call_command
from django.tasks import task

from crontask import cron

# Alias for one release: rows queued before classification moved still store these ``sessions.tasks`` paths.
from notifications.tasks import classify_run_task, reclassify_missing_envelopes_cron_task  # noqa: F401

from core.constants import TASK_PRIORITY_NOTIFICATION, TASK_PRIORITY_TITLING, TASK_QUEUE_INTERACTIVE
from core.utils import locked_task

logger = logging.getLogger("daiv.sessions")


# Hardcoded like the other housekeeping crons (see core.tasks.prune_db_task_results_cron_task)
# rather than config-driven: this is a fixed-cadence crash-recovery backstop, and the sessions app
# has no conf.py to feed the import-time @cron schedule.
@cron("*/5 * * * *")
@task
@locked_task(key="sync-stuck-runs")
def sync_stuck_runs_cron_task():
    """Reconcile non-terminal Runs periodically (crash-recovery backstop).

    Re-syncs task-backed runs from their linked DBTaskResult, reaps inline chat runs and job runs a
    worker crash left stuck in RUNNING (once the session heartbeat goes stale), and fails READY
    runs whose submitter stopped before queueing them. The normal
    path is the ``run_finished`` signal / streamer ``finally``; this is the safety net for
    missed transitions and hard crashes.

    ``locked_task`` (non-blocking) skips this tick if a prior run still holds the lock, so a
    pass that overruns the interval is never double-dispatched. The wrapped command raises
    ``CommandError`` on per-row failures, which fails this task's DBTaskResult so the error
    is visible to monitoring rather than silently swallowed.
    """
    call_command("sync_stuck_runs")


@cron("*/5 * * * *")
@task
@locked_task(key="resume-stalled-batches")
def resume_stalled_batches_cron_task():
    """Resume the coordinators whose delegated batch finished without a continuation reaching the task queue.

    The normal path is the ``run_finished`` signal (``sessions.delegation.DelegatedBatch.resume_after``); this is its
    backstop. Non-blocking lock, so a sweep that overruns the interval is never double-dispatched.
    """
    from sessions.delegation import DelegatedBatch

    queued = DelegatedBatch.resume_stalled()
    if queued:
        logger.info("resume_stalled_batches: queued %d continuation(s)", queued)


@cron("* * * * *")
@task
@locked_task(key="drain-inboxes")
def drain_inboxes_cron_task():
    """Start the runs inbox events are waiting for, and recover events whose run died with its slot.

    The normal paths drain when an event is posted and when a run ends (``sessions.inbox``); this backstop keeps a
    missed one to a minute. At most ``DRAIN_SWEEP_LIMIT`` sessions a tick; non-blocking lock, so a sweep that overruns
    the interval is never double-dispatched.
    """
    from sessions.inbox.complete import RunEnd
    from sessions.inbox.drain import Drain

    if recovered := RunEnd.recover_stale_events():
        logger.info("drain_inboxes: recovered %d event(s) from stale runs", recovered)
    for thread_id in Drain.sessions_to_drain():
        Drain(thread_id).start_logged()


@cron("* * * * *")
@task(queue_name=TASK_QUEUE_INTERACTIVE)
@locked_task(key="keep-inbox-claims-alive")
def keep_inbox_claims_alive_cron_task():
    """Heartbeat the slots the inbox claimed for runs whose task still waits for a worker, so a backlog of agent runs
    does not pass for a dead run. On the interactive queue, which agent runs never hold up."""
    from sessions.inbox.drain import Drain

    Drain.keep_queued_claims_alive()


@task(queue_name=TASK_QUEUE_INTERACTIVE)
async def classify_push_task(
    repo_id: str, branch: str, before: str, after: str, pusher_username: str, commit_count: int
) -> None:
    """Remember a push to an owned merge request's branch unless DAIV pushed its commit; enqueued a minute after the
    webhook so DAIV's own publish has recorded its commit by then."""
    from sessions.inbox.ownership import Ownerships

    await Ownerships(repo_id).aclassify_push(
        branch=branch, before=before, after=after, pusher_username=pusher_username, commit_count=commit_count
    )


@task(queue_name=TASK_QUEUE_INTERACTIVE)
async def evaluate_pipeline_watch_task(repo_id: str, ref: str, pipeline_id: int | None = None) -> None:
    """Judge CI for an owned branch and post the result to the owning session's inbox: the pipeline ``pipeline_id``,
    or without one the latest pipeline of each CI subject on the branch.

    Short and user-visible, so it runs on the interactive queue rather than behind agent runs.
    """
    from sessions.pipeline_watch.service import PipelineWatch

    watch = PipelineWatch(repo_id)
    if pipeline_id is None:
        await watch.aevaluate_latest(ref=ref)
    else:
        await watch.aevaluate(ref=ref, pipeline_id=pipeline_id)


@task(queue_name=TASK_QUEUE_INTERACTIVE)
async def settle_submodule_merge_task(repo_id: str, iid: int) -> None:
    """Settle the submodules of DAIV's sessions whose merge request ``iid`` of ``repo_id`` merged: record the merged
    commit in their parents where needed, then let their sessions archive (``sessions.submodule_merges``).

    A couple of platform reads per submodule, so it runs on the interactive queue rather than behind agent runs.
    """
    from sessions.submodule_merges import SubmoduleMerges

    await SubmoduleMerges(repo_id, iid).asettle()


@task(queue_name=TASK_QUEUE_INTERACTIVE, priority=TASK_PRIORITY_NOTIFICATION)
def sync_review_entries_task(run_id: str) -> None:
    """Show the code review ``run_id`` on the commit it reviews (:mod:`sessions.review_entries`). On the interactive
    queue: on the default one it would wait behind agent runs."""
    from sessions.review_entries import ReviewEntries

    ReviewEntries().sync(run_id)


@cron("*/5 * * * *")
@task(queue_name=TASK_QUEUE_INTERACTIVE)
@locked_task(key="sync-review-entries")
def sync_review_entries_cron_task():
    """Finish the review entries of runs that ended or were deleted without their sync, within ten minutes of the end.

    Non-blocking lock, so a sweep that overruns the interval is never double-dispatched.
    """
    from sessions.review_entries import ReviewEntries

    ReviewEntries().sweep()


@cron("*/10 * * * *")
@task
@locked_task(key="reconcile-pipeline-watches")
async def reconcile_pipeline_watches_cron_task():
    """Re-read the CI a webhook did not report for an owned merge request.

    Non-blocking lock, so a sweep that overruns the interval is never double-dispatched.
    """
    from sessions.pipeline_watch.reconciler import WatchReconciler

    touched = await WatchReconciler().areconcile()
    logger.info("reconcile_pipeline_watches: re-judged %d branch(es)", touched)


@task(queue_name=TASK_QUEUE_INTERACTIVE, priority=TASK_PRIORITY_TITLING)
def generate_title_task(pk: str, prompt: str, repo_id: str, ref: str = "") -> None:
    """Overwrite a chat Session's heuristic title with an LLM-generated one.

    The write lands only while the title is still the heuristic one ``prompt`` gave it, so a rename is kept.

    Failures propagate to django-tasks (which logs + marks the task failed); the heuristic title set synchronously
    remains.
    """
    from sessions.live.notify import session_changed
    from sessions.models import Session, SpendTask
    from sessions.spend_recording import BackgroundSpend
    from sessions.titling import TitlerNotConfiguredError, generate_title, heuristic_title

    session = Session.objects.select_related("user").filter(pk=pk).first()
    if session is None:
        logger.warning("generate_title_task: session with pk=%s not found, skipping", pk)
        return

    try:
        with BackgroundSpend(SpendTask.TITLE, session=session, repo_id=repo_id):
            title = generate_title(
                prompt,
                repo_id=repo_id,
                ref=ref,
                run_metadata={"entity_type": "session", "entity_pk": pk, "repo_id": repo_id, "ref": ref},
            )
    except TitlerNotConfiguredError:
        logger.exception(
            "generate_title_task: model not configured for session pk=%s — feature disabled until API key is set", pk
        )
        return

    if not Session.objects.filter(pk=pk, title=heuristic_title(prompt)).update(title=title):
        logger.info("generate_title_task: session pk=%s was renamed, keeping its title", pk)
        return
    session_changed(pk)


@task(queue_name=TASK_QUEUE_INTERACTIVE, priority=TASK_PRIORITY_TITLING)
def generate_batch_title_task(batch_id: str, prompt: str) -> None:
    """Generate a single LLM title for a Run batch and apply it to every untitled member.

    One LLM call per batch instead of one per run. Repo/ref context is omitted because batch
    members typically span repos. Only rows with an empty ``title`` are updated, so synchronous
    titles (e.g. scheduled-run templates) are preserved. The same title is stamped on each
    affected run's Session when the session title is still empty.
    """
    from sessions.live.notify import session_changed
    from sessions.models import Run, Session, SpendTask
    from sessions.spend_recording import BackgroundSpend
    from sessions.titling import TitlerNotConfiguredError, generate_title

    first_run = Run.objects.select_related("user").filter(batch_id=batch_id).order_by("created_at").first()
    try:
        with BackgroundSpend(SpendTask.TITLE, person=first_run):
            title = generate_title(prompt, run_metadata={"entity_type": "run_batch", "batch_id": batch_id})
    except TitlerNotConfiguredError:
        logger.exception(
            "generate_batch_title_task: model not configured for batch_id=%s — feature disabled until API key is set",
            batch_id,
        )
        return

    updated = Run.objects.filter(batch_id=batch_id, title="").update(title=title)
    # Backfill the parent session title too — a fresh batch creates one session per run,
    # each with an empty title until this titler lands.
    untitled = set(Session.objects.filter(runs__batch_id=batch_id, title="").values_list("thread_id", flat=True))
    Session.objects.filter(pk__in=untitled, title="").update(title=title)
    for thread_id in untitled:
        session_changed(thread_id)
    if updated == 0:
        logger.warning(
            "generate_batch_title_task: no rows updated for batch_id=%s (stale batch or all already titled)", batch_id
        )
    else:
        logger.info("generate_batch_title_task: updated %d runs for batch_id=%s", updated, batch_id)
