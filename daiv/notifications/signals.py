from __future__ import annotations

import logging

from django.conf import settings
from django.db import Error as DatabaseError
from django.db import transaction
from django.db.models.signals import m2m_changed, post_delete, post_save, pre_delete
from django.dispatch import receiver
from django.utils import timezone

from plugins.models import Plugin
from plugins.signals import plugin_hooks_changed
from sessions.models import Run, RunStatus, SessionOrigin
from sessions.signal_defs import (
    batch_viewed,
    default_model_refused,
    inbox_paused,
    run_ended,
    run_finished,
    session_viewed,
    watch_exhausted,
)

from accounts.models import User
from automation.signals import message_blocked
from codebase.models import ServiceAccountRepository
from notifications.audience import poke_question_holders, resolve_audience
from notifications.choices import ChannelType
from notifications.inbox_notifiers import emit_inbox_paused
from notifications.models import Notification, RunAudience, UserChannelBinding, publish_unread_changed
from notifications.plugin_notifiers import emit_message_blocked, emit_plugin_hooks_changed
from notifications.policy import about_batch, about_schedule, about_session, woke_on_ci_failure
from notifications.schedule_notifiers import emit_schedule_dispatch_failed
from notifications.service_account_notifiers import emit_default_model_refused
from notifications.tasks import classify_run_task
from notifications.watch_notifiers import emit_watch_exhausted
from schedules.models import ScheduledJob
from schedules.signals import schedule_dispatch_failed, schedule_viewed

logger = logging.getLogger("daiv.notifications")


@receiver(run_finished, dispatch_uid="notifications.classify_on_run_finished")
def classify_on_run_finished(sender, run, **kwargs) -> None:
    """Enqueue post-run classification for all non-chat origins (SCHEDULE + webhooks + prompt-driven).

    Universal gate: every terminal, non-chat run gets a RunEnvelope, including a ``never_started`` FAILED one,
    which still deserves a ``failed`` envelope + failure notification unless nothing failed
    (``NEVER_RAN_MESSAGES``); only a ``classify_eligible`` one, so a run a worker shutdown stopped and DAIV
    enqueued again (``RunRequeue``) tells no one it failed.

    Exception-safe: classification must never affect the run lifecycle.
    """
    try:
        if run.trigger_type not in SessionOrigin.classified() or not run.classify_eligible:
            return
        if run.status not in RunStatus.terminal():
            return
        classify_run_task.enqueue(str(run.pk))
    except Exception:
        logger.exception("classify_on_run_finished: failed to enqueue classification for run=%s", run.pk)


@receiver(run_ended, dispatch_uid="notifications.classify_ci_woken_chat_run")
def classify_ci_woken_chat_run(sender, run, **kwargs) -> None:
    """Enqueue classification for a ``chat`` run that also took a waking CI failure, which ``run_finished`` never
    reaches: the drain names a run after its top request, so a queued chat message leads a run that also answers CI,
    and the owner is still owed its outcome (FR-018). Exception-safe, like :func:`classify_on_run_finished`."""
    try:
        if run.trigger_type != SessionOrigin.CHAT or run.status not in RunStatus.terminal():
            return
        if woke_on_ci_failure(run):
            classify_run_task.enqueue(str(run.pk))
    except Exception:
        logger.exception("classify_ci_woken_chat_run: failed to enqueue classification for run=%s", run.pk)


@receiver(run_ended, dispatch_uid="notifications.store_run_audience")
def store_run_audience(sender, run, **kwargs) -> None:
    """Store the audience of a service account's run as it ends, muted or not, so its notifications and Needs you
    reach people. Errors are logged, never raised, and roll back only this receiver's savepoint."""
    try:
        if run.status not in RunStatus.terminal() or run.service_account is None:
            return
        with transaction.atomic():
            resolve_audience(run)
    except Exception:
        logger.exception("store_run_audience: failed to store the audience of run=%s", run.pk)


@receiver(post_save, sender=Run, dispatch_uid="notifications.retried_run_needs_you")
def recount_needs_you_on_account_retry(sender, instance, created=False, **kwargs) -> None:
    """A service account's new prompt-driven run retries its failed runs of the same prompt on the same repository in
    other sessions, which leave Needs you: poke the people who hear those."""
    if not created or not instance.prompt or instance.trigger_type not in SessionOrigin.prompt_driven():
        return
    if instance.service_account is None:
        return
    members = (
        RunAudience.objects
        .filter(
            run__user_id=instance.user_id,
            run__status=RunStatus.FAILED,
            run__repo_id=instance.repo_id,
            run__prompt=instance.prompt,
        )
        .exclude(run__session_id=instance.session_id)
        .order_by()
        .values_list("user_id", flat=True)
        .distinct()
    )
    for user_id in members:
        publish_unread_changed(user_id)


@receiver(watch_exhausted, dispatch_uid="notifications.on_watch_exhausted")
def on_watch_exhausted(sender, ownership, session, failing_jobs, pipeline_url, sha, **kwargs) -> None:
    """Tell the merge request's owner the CI watch gave up; swallow errors so the signal never propagates."""
    try:
        emit_watch_exhausted(
            ownership=ownership, session=session, failing_jobs=failing_jobs, pipeline_url=pipeline_url, sha=sha
        )
    except Exception:
        logger.exception("on_watch_exhausted: unexpected error for thread_id=%s", session.thread_id)


@receiver(inbox_paused, dispatch_uid="notifications.on_inbox_paused")
def on_inbox_paused(sender, session, first_blocked_event_id, runs_in_a_row, **kwargs) -> None:
    """Tell the session owner DAIV stopped waking the session on its own; swallow errors so the signal never
    propagates."""
    try:
        emit_inbox_paused(session=session, first_blocked_event_id=first_blocked_event_id, runs_in_a_row=runs_in_a_row)
    except Exception:
        logger.exception("on_inbox_paused: unexpected error for thread_id=%s", session.thread_id)


@receiver(schedule_dispatch_failed, dispatch_uid="notifications.on_schedule_dispatch_failed")
def on_schedule_dispatch_failed(sender, schedule_pk, **kwargs) -> None:
    """Tell the schedule owner its dispatches are failing; swallow errors so the signal never propagates."""
    try:
        emit_schedule_dispatch_failed(schedule_pk)
    except Exception:
        logger.exception("on_schedule_dispatch_failed: unexpected error for schedule=%s", schedule_pk)


@receiver(default_model_refused, dispatch_uid="notifications.on_default_model_refused")
def on_default_model_refused(sender, account, model, **kwargs) -> None:
    """Tell every active admin a service account's job was refused for its default model; swallow errors so the
    signal never propagates."""
    try:
        emit_default_model_refused(account.pk, model)
    except Exception:
        logger.exception("on_default_model_refused: unexpected error for account=%s", account.pk)


@receiver(plugin_hooks_changed, dispatch_uid="notifications.on_plugin_hooks_changed")
def on_plugin_hooks_changed(sender, plugin, hooks, change, **kwargs) -> None:
    """Tell a plugin's owner which hooks changed; swallow errors, since the new version is already in place."""
    try:
        emit_plugin_hooks_changed(plugin, hooks, change)
    except Exception:
        logger.exception("on_plugin_hooks_changed: unexpected error for plugin=%s", plugin.pk)


@receiver(message_blocked, dispatch_uid="notifications.on_message_blocked")
def on_message_blocked(sender, plugin_ids, run_id, **kwargs) -> None:
    """Tell the owners of the plugins ``plugin_ids`` that their hooks blocked the message of a run nobody watches;
    swallow errors, since the message is blocked either way."""
    try:
        run = Run.objects.select_related("session").get(pk=run_id)
        if run.trigger_type == SessionOrigin.CHAT:
            return
        plugins = list(Plugin.objects.select_related("user").filter(pk__in=plugin_ids))
    except Exception:
        logger.exception("on_message_blocked: unexpected error for run=%s", run_id)
        return
    for plugin in plugins:
        try:
            emit_message_blocked(plugin, run)
        except Exception:
            logger.exception("on_message_blocked: unexpected error for run=%s plugin=%s", run_id, plugin.pk)


@receiver(post_save, sender=ScheduledJob, dispatch_uid="notifications.schedule_saved_needs_you")
@receiver(post_delete, sender=ScheduledJob, dispatch_uid="notifications.schedule_deleted_needs_you")
def recount_needs_you_on_schedule_change(sender, instance, created=False, update_fields=None, **kwargs) -> None:
    """A schedule that starts or stops failing, is disabled or is deleted can move its owner's Needs you, or every
    active admin's when a service account owns it; a new one, or a save that writes neither, cannot."""
    if created or (update_fields is not None and not ScheduledJob.IS_FAILING_FIELDS & update_fields):
        return
    if User.objects.service_accounts().filter(pk=instance.user_id).exists():
        User.poke_active_admins()
        return
    publish_unread_changed(instance.user_id)


@receiver(
    m2m_changed,
    sender=ServiceAccountRepository.subscribers.through,
    dispatch_uid="notifications.subscribers_changed_needs_you",
)
def recount_needs_you_on_subscription_change(sender, instance, action, reverse, **kwargs) -> None:
    """A person subscribed to a repository on a service account's list, or taken off it, takes or leaves its waiting
    questions there. ``instance`` is the person when the change was made from their side."""
    if action not in ("post_add", "post_remove"):
        return
    if reverse:
        poke_question_holders(user=instance)
    else:
        poke_question_holders(run__user=instance.service_account_id, run__session__repo_id=instance.repo_id)


@receiver(post_delete, sender=ServiceAccountRepository, dispatch_uid="notifications.repository_unlisted_needs_you")
def recount_needs_you_on_unlisting(sender, instance, **kwargs) -> None:
    """A repository taken off a service account's list leaves its waiting questions there to the admins."""
    poke_question_holders(run__user=instance.service_account_id, run__session__repo_id=instance.repo_id)


@receiver(post_save, sender=settings.AUTH_USER_MODEL, dispatch_uid="notifications.user_activation_needs_you")
def recount_needs_you_on_activation(sender, instance, created, update_fields=None, **kwargs) -> None:
    """A subscriber switched off or on leaves or takes back their waiting questions; a service account's alerts and
    failing schedules leave or enter every active admin's Needs you."""
    if created or (update_fields is not None and "is_active" not in update_fields):
        return
    if not instance.is_service_account:
        poke_question_holders(user=instance)
    elif instance.lists_admin_alerts() or ScheduledJob.objects.filter(user=instance).failing().exists():
        User.poke_active_admins()


@receiver(pre_delete, sender=settings.AUTH_USER_MODEL, dispatch_uid="notifications.user_deleted_needs_you")
def recount_needs_you_on_user_deletion(sender, instance, **kwargs) -> None:
    """A deleted subscriber leaves their waiting questions; read before the deletion takes their audience rows."""
    poke_question_holders(user=instance)


def _read_on_visit(user, condition, what: str) -> None:
    """Mark ``user``'s notifications about what they opened read; a failure is logged and the page renders anyway."""
    try:
        with transaction.atomic():
            Notification.mark_read_matching(user, condition())
    except DatabaseError:
        logger.exception("Failed to mark the notifications about %s read for user %s", what, user.pk)


@receiver(session_viewed, dispatch_uid="notifications.read_on_session_view")
def read_on_session_view(sender, session, user, **kwargs) -> None:
    _read_on_visit(user, lambda: about_session(session.thread_id), f"session {session.thread_id}")


@receiver(batch_viewed, dispatch_uid="notifications.read_on_batch_view")
def read_on_batch_view(sender, batch_id, user, **kwargs) -> None:
    _read_on_visit(user, lambda: about_batch(batch_id), f"batch {batch_id}")


@receiver(schedule_viewed, dispatch_uid="notifications.read_on_schedule_view")
def read_on_schedule_view(sender, schedule, user, **kwargs) -> None:
    _read_on_visit(user, lambda: about_schedule(schedule.pk), f"schedule {schedule.pk}")


@receiver(post_save, sender=settings.AUTH_USER_MODEL, dispatch_uid="notifications.sync_email_binding")
def sync_email_binding(sender, instance, created, **kwargs) -> None:
    """Ensure the user always has a verified email channel binding.

    On creation, creates the initial binding. On update, syncs the binding address
    if the user's email has changed.
    """
    if not instance.email:
        return

    update_fields = kwargs.get("update_fields")
    if update_fields is not None and "email" not in update_fields:
        return

    try:
        binding = UserChannelBinding.objects.filter(user=instance, channel_type=ChannelType.EMAIL).first()
        if binding is None:
            UserChannelBinding.objects.create(
                user=instance,
                channel_type=ChannelType.EMAIL,
                address=instance.email,
                is_verified=True,
                verified_at=timezone.now(),
            )
        elif binding.address != instance.email:
            binding.address = instance.email
            binding.is_verified = True
            binding.verified_at = timezone.now()
            binding.save(update_fields=["address", "is_verified", "verified_at", "modified"])
    except DatabaseError:
        logger.exception("Failed to sync email binding for user %s (pk=%s)", instance, instance.pk)
