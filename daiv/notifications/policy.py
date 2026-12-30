from __future__ import annotations

import logging
from datetime import timedelta
from typing import TYPE_CHECKING

from django.db.models import CharField, Exists, F, OuterRef, Q, Value
from django.db.models.functions import Cast, Replace
from django.db.models.lookups import In
from django.utils import timezone

from notifications.choices import EnvelopeStatus, EventType

if TYPE_CHECKING:
    import uuid

logger = logging.getLogger("daiv.notifications")

# Opaque namespacing keys for the per-run / per-batch dedup, stored on Notification.source_type and
# pinned by the unique constraint. Spelled once here so the emit and the re-drive can't drift.
SOURCE_RUN = "sessions.Run"
SOURCE_BATCH = "sessions.Batch"
SOURCE_SESSION = "sessions.Session"
SOURCE_SCHEDULE = "schedules.ScheduledJob"
SOURCE_USER = "accounts.User"
SOURCE_EXPIRING_KEY = "accounts.APIKey"
SOURCE_PLUGIN = "plugins.Plugin"

# Recency floor so a first deploy of universal classification never sweeps every historical webhook/job
# run into paid classification; the notification relevance window reuses this same value.
RECLASSIFY_MAX_AGE = timedelta(hours=24)

NOTIFY_WORTHY_STATUSES = frozenset({
    EnvelopeStatus.FOUND_ISSUES,
    EnvelopeStatus.NEEDS_ATTENTION,
    EnvelopeStatus.NEEDS_INPUT,
    EnvelopeStatus.FAILED,
})

STATUS_TONES = {
    EnvelopeStatus.FAILED: "failure",
    EnvelopeStatus.FOUND_ISSUES: "warning",
    EnvelopeStatus.NEEDS_ATTENTION: "warning",
    EnvelopeStatus.NEEDS_INPUT: "warning",
    EnvelopeStatus.ALL_CLEAR: "success",
}


def is_schedule_run(run) -> bool:
    """True when ``run`` belongs to a session with a still-loadable ScheduledJob."""
    session = run.session if run.session_id else None
    return session is not None and session.scheduled_job_id is not None and session.scheduled_job is not None


def notify_worthy(status: str) -> bool:
    """Whether an envelope status is worth a look; ``all-clear`` is silent (it lives in the Feed).
    Per-run delivery decisions go through ``notifies()``, which adds the run-level exceptions."""
    return status in NOTIFY_WORTHY_STATUSES


def notifies(run, status: str) -> bool:
    """Whether this run's outcome notifies. A webhook question is already posted on the forge, mentioning the asker,
    and so is a merge request job's (``runs_alone``) when its requester has a platform account to mention. A run a CI
    failure woke always tells its owner how it ended, ``all-clear`` included (FR-018)."""
    from sessions.models import SessionOrigin

    asked_on_the_forge = run.trigger_type in SessionOrigin.webhooks() or (run.runs_alone and run.external_username)
    worthy = False if status == EnvelopeStatus.NEEDS_INPUT and asked_on_the_forge else notify_worthy(status)
    return worthy or woke_on_ci_failure(run)


def woken_by_ci_failure() -> Exists:
    """A ``Run`` filter matching the runs that took a waking ``ci_failed`` inbox event."""
    from sessions.models import EventKind, InboxEvent

    return Exists(InboxEvent.objects.filter(run=OuterRef("pk"), kind=EventKind.CI_FAILED, wake=True))


def woke_on_ci_failure(run) -> bool:
    """Whether ``run`` took a waking ``ci_failed`` inbox event."""
    from sessions.models import EventKind, InboxEvent

    return InboxEvent.objects.filter(run_id=run.pk, kind=EventKind.CI_FAILED, wake=True).exists()


def status_severity(status: str) -> int:
    """Rank a classified run for a list that is then capped.

    An unranked status sorts *first* — under a cap, being dropped is the one outcome a reader
    cannot recover from.
    """
    try:
        return EnvelopeStatus.worst_first().index(status)
    except ValueError:
        logger.error("status_severity: unranked envelope status %r, sorting it first", status)
        return -1


def within_relevance_window(finished_at) -> bool:
    """Notify only for runs that finished recently.

    The window reuses ``RECLASSIFY_MAX_AGE`` (one shared knob): inside it we prefer late delivery over
    dropping, so an outage-delayed but genuinely-recent run still notifies.
    """
    if finished_at is None:
        return False
    now = timezone.now()
    return finished_at >= now - RECLASSIFY_MAX_AGE


def notification_source_for_run(run, total: int) -> tuple[str, str, EventType]:
    """The (source_type, source_id, event_type) a classified run's notification is keyed on.

    A batch of >1 rolls up to one JOB_BATCH_FINISHED per (recipient, batch); a single-repo submit
    (total == 1, but still carries a batch_id) and webhook runs are per-run. The emit and the re-drive
    both key through this function so their "already delivered?" lookups cannot diverge.
    """
    if run.batch_id is not None and total > 1:
        return SOURCE_BATCH, str(run.batch_id), EventType.JOB_BATCH_FINISHED
    event_type = EventType.SCHEDULE_FINISHED if is_schedule_run(run) else EventType.JOB_FINISHED
    return SOURCE_RUN, str(run.pk), event_type


def notification_source_for_watch(session, sha: str) -> tuple[str, str, EventType]:
    """The key a pipeline-watch give-up is deduped on: one per commit DAIV pushed, so retrying the same failing
    pipeline does not notify again, while a later commit that also runs out of attempts does."""
    return SOURCE_SESSION, f"{session.thread_id}:{sha}", EventType.PIPELINE_WATCH_EXHAUSTED


def notification_source_for_inbox_pause(session, first_blocked_event_id: str) -> tuple[str, str, EventType]:
    """The key a session pausing after runs in a row is deduped on: the first event the limit blocked, so one streak
    notifies once however many events it blocks."""
    return SOURCE_SESSION, f"{session.thread_id}:{first_blocked_event_id}", EventType.INBOX_PAUSED


def notification_source_for_schedule_failure(schedule) -> tuple[str, str, EventType]:
    """The key a schedule's dispatch failure is deduped on: one notice per failing streak."""
    return SOURCE_SCHEDULE, f"{schedule.pk}:{schedule.failing_since.isoformat()}", EventType.SCHEDULE_DISPATCH_FAILED


def notification_source_for_default_model_refused(account) -> tuple[str, str, EventType]:
    """The key a service account's job refused for its default model is deduped on: one notice per failure streak."""
    return (
        SOURCE_USER,
        f"{account.pk}:{account.default_model_failing_since.isoformat()}",
        EventType.SERVICE_ACCOUNT_MODEL_REFUSED,
    )


def notification_source_for_key_expiry(key, *, expired: bool) -> tuple[str, str, EventType]:
    """The key a service account's API key alert is deduped on: one notice per key and stage, expiring or expired."""
    event_type = EventType.SERVICE_ACCOUNT_KEY_EXPIRED if expired else EventType.SERVICE_ACCOUNT_KEY_EXPIRING
    return SOURCE_EXPIRING_KEY, str(key.pk), event_type


def unnotified_admins(source_type: str, source_id: str, event_type: EventType) -> list:
    """The active admins with no notification under this key yet, so a notice lost to an error goes out next time."""
    from accounts.models import User
    from notifications.models import Notification

    notified = Notification.objects.filter(source_type=source_type, source_id=source_id, event_type=event_type)
    return list(User.objects.active_admins().exclude(pk__in=notified.values("recipient_id")))


def about_session(thread_id: str) -> Q:
    """The notifications about the session ``thread_id``: its runs' and its own (a CI give-up, a pause)."""
    from sessions.models import Run

    run_ids = Run.objects.filter(session_id=thread_id).order_by().values(undashed=_undashed(Cast("pk", CharField())))
    return Q(In(_undashed(F("source_id")), run_ids), source_type=SOURCE_RUN) | Q(
        source_type=SOURCE_SESSION, source_id__startswith=f"{thread_id}:"
    )


def _undashed(uuid_text) -> Replace:
    """A UUID as text without dashes, which SQLite stores and PostgreSQL's cast to text spells with them."""
    return Replace(uuid_text, Value("-"), Value(""))


def about_batch(batch_id: uuid.UUID) -> Q:
    """The rollup notification about the batch ``batch_id``."""
    return Q(source_type=SOURCE_BATCH, source_id=str(batch_id))


def about_schedule(schedule_pk: int) -> Q:
    """The notifications about the schedule ``schedule_pk``: its dispatch failures."""
    return Q(source_type=SOURCE_SCHEDULE, source_id__startswith=f"{schedule_pk}:")


def batch_status_tone(notable: int, total: int) -> str:
    """Single source of truth for a batch's aggregate tone, shared by the email pill and the
    RocketChat attachment so the two channels can never disagree. ``notable == 0`` is all-clear
    (only reachable defensively — a notified batch always has notable > 0)."""
    if notable == 0:
        return "success"
    if notable == total:
        return "failure"
    return "warning"


def envelope_tone(status: str) -> str:
    """A single run's tone, shared by the email pill and the RocketChat attachment so the two
    channels agree. An untoned status renders as a failure, never green."""
    if (tone := STATUS_TONES.get(status)) is None:
        logger.error("envelope_tone: untoned envelope status %r, rendering it as a failure", status)
        return "failure"
    return tone
