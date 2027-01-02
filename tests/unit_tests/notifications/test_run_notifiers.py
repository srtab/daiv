import json
import logging
import uuid
from unittest.mock import patch

from django.template.loader import render_to_string
from django.urls import reverse
from django.utils import timezone, translation

import pytest
from allauth.socialaccount.models import SocialAccount
from notifications.channels.renderers import rocketchat, telegram
from notifications.choices import ChannelType, EnvelopeStatus, EventType
from notifications.models import Notification, NotificationDelivery, RunAudience, RunEnvelope
from notifications.policy import NOTIFY_WORTHY_STATUSES, RECLASSIFY_MAX_AGE
from notifications.run_notifiers import (
    ACTIONABLE_CONTEXT_LIMIT,
    MERGE_REQUEST_URLS_CONTEXT_LIMIT,
    NOTABLE_RUNS_CONTEXT_LIMIT,
    deliver_to_recipients,
    emit_run_notification,
    resolve_batch_recipients,
    resolve_recipients,
)
from notifications.tasks import _redrive_run
from sessions.legs import NOT_RUN_MERGED
from sessions.models import EventKind, EventState, Run, RunStatus, Session, SessionOrigin

from accounts.models import Role, User
from codebase.models import RepositoryAccess
from core.provider_failures import stored_failure_message
from schedules.models import Frequency, ScheduledJob
from tests.unit_tests.conftest import choose_language
from tests.unit_tests.notifications.conftest import LONGEST_REPO
from tests.unit_tests.sessions.conftest import grant_read_access
from tests.unit_tests.sessions.inbox.conftest import make_event
from tests.unit_tests.translation_stub import catalog, shipped


def _session(*, origin=SessionOrigin.API_JOB, thread_id="thread-run-1", repo_id="x/y", **kwargs):
    return Session.objects.create(thread_id=thread_id, origin=origin, repo_id=repo_id, **kwargs)


def _run(session, *, trigger_type=SessionOrigin.API_JOB, status=RunStatus.SUCCESSFUL, repo_id="x/y", **kwargs):
    return Run.objects.create(session=session, trigger_type=trigger_type, status=status, repo_id=repo_id, **kwargs)


def _classified_run(
    session,
    *,
    status=EnvelopeStatus.FOUND_ISSUES,
    count=1,
    summary="s",
    trigger_type=SessionOrigin.API_JOB,
    muted=None,
    user=None,
    finished_at=None,
    **kwargs,
):
    run = _run(
        session,
        trigger_type=trigger_type,
        status=RunStatus.SUCCESSFUL,
        user=user,
        muted=muted,
        finished_at=finished_at or timezone.now(),
        **kwargs,
    )
    actionable = (
        [{"id": "0", "kind": "bug", "label": "x", "ref": "y", "schema_version": 1}]
        if status == EnvelopeStatus.FOUND_ISSUES and count
        else []
    )
    envelope = RunEnvelope.objects.create(run=run, status=status, summary=summary, actionable=actionable)
    return run, envelope


def _make_run_batch(user, *, statuses, repos=None, batch_id=None, scheduled_job=None):
    """Create one Run per status, each in its own Session, all sharing one ``batch_id``.

    Mirrors the old activity-batch helper. Siblings live in separate sessions so the
    one-active-per-session constraint never fires (batch grouping is by ``batch_id``,
    which spans sessions).
    """
    bid = batch_id or uuid.uuid4()
    repos = repos or [f"acme/repo{i}" for i in range(len(statuses))]
    trigger = SessionOrigin.SCHEDULE if scheduled_job else SessionOrigin.API_JOB
    runs = []
    for i, status in enumerate(statuses):
        session = Session.objects.create(
            thread_id=str(uuid.uuid4()), origin=trigger, repo_id=repos[i], user=user, scheduled_job=scheduled_job
        )
        runs.append(
            Run.objects.create(
                session=session, trigger_type=trigger, repo_id=repos[i], status=status, user=user, batch_id=bid
            )
        )
    return runs


def _classify(run, status, *, count=0, summary=""):
    actionable = (
        [{"id": "0", "kind": "bug", "label": "x", "ref": "y", "schema_version": 1}]
        if status == EnvelopeStatus.FOUND_ISSUES
        else []
    )
    return RunEnvelope.objects.create(run=run, status=status, summary=summary, actionable=actionable)


@pytest.mark.django_db
class TestRunBatchRollup:
    def _finish(self, run):
        run.finished_at = timezone.now()
        run.save(update_fields=["finished_at"])

    def test_rollup_fires_only_after_all_siblings_classified(self, member_user, email_binding):
        a, b = _make_run_batch(member_user, statuses=[RunStatus.SUCCESSFUL, RunStatus.SUCCESSFUL])
        for r in (a, b):
            self._finish(r)
        env_a = _classify(a, EnvelopeStatus.FOUND_ISSUES)
        emit_run_notification(a, env_a)
        assert Notification.objects.filter(event_type="job_batch.finished").count() == 0  # b not classified yet

        env_b = _classify(b, EnvelopeStatus.ALL_CLEAR)
        emit_run_notification(b, env_b)
        rollups = Notification.objects.filter(recipient=member_user, event_type="job_batch.finished")
        assert rollups.count() == 1
        rollup = rollups.get()
        assert rollup.context["notable_count"] == 1
        assert rollup.context["total"] == 2

    def test_rollup_breakdown_counts_each_envelope_status(self, member_user, email_binding):
        """The rollup decomposes the batch per envelope status. A one-of-each mix catches a swapped
        Count(filter=...) that the notable-only assertion above would miss."""
        runs = _make_run_batch(member_user, statuses=[RunStatus.SUCCESSFUL] * 4)
        statuses = [
            EnvelopeStatus.FOUND_ISSUES,
            EnvelopeStatus.NEEDS_ATTENTION,
            EnvelopeStatus.FAILED,
            EnvelopeStatus.ALL_CLEAR,
        ]
        for run, status in zip(runs, statuses, strict=True):
            self._finish(run)
            emit_run_notification(run, _classify(run, status))

        ctx = Notification.objects.get(recipient=member_user, event_type="job_batch.finished").context
        assert ctx["found_count"] == 1
        assert ctx["needs_attention_count"] == 1
        assert ctx["failed_count"] == 1
        assert ctx["all_clear_count"] == 1
        assert ctx["notable_count"] == 3
        assert ctx["total"] == 4
        assert ctx["needs_input_count"] == 0
        # notable (3) < total (4) → the partial "warning" tone the email pill colours amber.
        assert ctx["status_tone"] == "warning"
        assert ctx["status_label"] == "Needs attention"

    def test_rollup_tone_is_failure_when_every_run_is_notable(self, member_user, email_binding):
        """When no run is all-clear (notable == total) the tone escalates to failure (red pill),
        mirroring the RocketChat renderer's notable-vs-total thresholds."""
        runs = _make_run_batch(member_user, statuses=[RunStatus.SUCCESSFUL, RunStatus.FAILED])
        for run, status in zip(runs, [EnvelopeStatus.FOUND_ISSUES, EnvelopeStatus.FAILED], strict=True):
            self._finish(run)
            emit_run_notification(run, _classify(run, status))

        ctx = Notification.objects.get(recipient=member_user, event_type="job_batch.finished").context
        assert ctx["notable_count"] == ctx["total"] == 2
        assert ctx["status_tone"] == "failure"

    def test_a_leg_follow_up_not_run_is_neither_failed_nor_notable_in_its_batch(self, member_user, email_binding):
        runs = _make_run_batch(member_user, statuses=[RunStatus.SUCCESSFUL, RunStatus.FAILED, RunStatus.SUCCESSFUL])
        runs[1].error_message = NOT_RUN_MERGED
        runs[1].save(update_fields=["error_message"])
        for run in runs:
            self._finish(run)
        for run in runs[:2]:
            emit_run_notification(run, _classify(run, EnvelopeStatus.ALL_CLEAR, summary=run.error_message))
        emit_run_notification(runs[2], _classify(runs[2], EnvelopeStatus.FOUND_ISSUES))

        ctx = Notification.objects.get(recipient=member_user, event_type="job_batch.finished").context
        assert (ctx["failed_count"], ctx["notable_count"], ctx["all_clear_count"]) == (0, 1, 2)

    def test_all_clear_batch_is_silent(self, member_user, email_binding):
        a, b = _make_run_batch(member_user, statuses=[RunStatus.SUCCESSFUL, RunStatus.SUCCESSFUL])
        for r, env_status in ((a, EnvelopeStatus.ALL_CLEAR), (b, EnvelopeStatus.ALL_CLEAR)):
            self._finish(r)
            emit_run_notification(r, _classify(r, env_status))
        assert Notification.objects.filter(event_type="job_batch.finished").count() == 0

    def test_muted_batch_is_silent(self, member_user, run_schedule):
        run_schedule.muted = True
        run_schedule.save(update_fields=["muted"])
        a, b = _make_run_batch(
            member_user, statuses=[RunStatus.SUCCESSFUL, RunStatus.SUCCESSFUL], scheduled_job=run_schedule
        )
        for r in (a, b):
            self._finish(r)
            emit_run_notification(r, _classify(r, EnvelopeStatus.FAILED))
        assert Notification.objects.filter(event_type="job_batch.finished").count() == 0

    def test_concurrent_last_siblings_create_one_rollup(self, member_user, caplog):
        a, b = _make_run_batch(member_user, statuses=[RunStatus.SUCCESSFUL, RunStatus.SUCCESSFUL])
        for r in (a, b):
            self._finish(r)
        _classify(a, EnvelopeStatus.FAILED)
        _classify(b, EnvelopeStatus.FAILED)
        # Both observe all-classified before either inserts; the second hits the IntegrityError path.
        emit_run_notification(a, a.envelope)
        with caplog.at_level(logging.DEBUG, logger="daiv.notifications"):
            emit_run_notification(b, b.envelope)
        assert Notification.objects.filter(event_type="job_batch.finished").count() == 1
        assert any("already exists" in rec.message for rec in caplog.records)

    def test_single_run_batch_falls_back_to_per_run(self, member_user, email_binding):
        (a,) = _make_run_batch(member_user, statuses=[RunStatus.SUCCESSFUL])
        self._finish(a)
        emit_run_notification(a, _classify(a, EnvelopeStatus.FOUND_ISSUES))
        assert Notification.objects.filter(event_type="job.finished").count() == 1
        assert Notification.objects.filter(event_type="job_batch.finished").count() == 0

    def test_schedule_batch_fans_out_to_subscribers(self, member_user, run_schedule):
        sub = User.objects.create_user(username="batch_sub", email="batch_sub@test.com", password="x")  # noqa: S106
        run_schedule.subscribers.add(sub)
        a, b = _make_run_batch(
            member_user, statuses=[RunStatus.SUCCESSFUL, RunStatus.SUCCESSFUL], scheduled_job=run_schedule
        )
        for r in (a, b):
            self._finish(r)
            emit_run_notification(r, _classify(r, EnvelopeStatus.FOUND_ISSUES))
        assert Notification.objects.filter(recipient=member_user, event_type="job_batch.finished").count() == 1
        assert Notification.objects.filter(recipient=sub, event_type="job_batch.finished").count() == 1

    def test_batch_without_recipients_logs_warning(self, caplog):
        """A completed, notable batch whose runs resolve no recipient (webhook actor with no account)
        is a dropped rollup — it logs a warning rather than vanishing silently."""
        a, b = _make_run_batch(None, statuses=[RunStatus.SUCCESSFUL, RunStatus.SUCCESSFUL])
        for r in (a, b):
            self._finish(r)
        _classify(a, EnvelopeStatus.FAILED)
        _classify(b, EnvelopeStatus.FAILED)
        emit_run_notification(a, a.envelope)
        with caplog.at_level(logging.WARNING, logger="daiv.notifications"):
            emit_run_notification(b, b.envelope)
        assert Notification.objects.filter(event_type="job_batch.finished").count() == 0
        assert any("no resolvable recipients" in rec.message for rec in caplog.records)

    def test_batch_duration_spans_earliest_start_to_latest_finish(self, member_user, email_binding):
        """The rollup's duration is the wall-clock span across siblings (earliest start → latest
        finish), not any single run's duration."""
        from datetime import timedelta

        a, b = _make_run_batch(member_user, statuses=[RunStatus.SUCCESSFUL, RunStatus.SUCCESSFUL])
        t0 = timezone.now() - timedelta(minutes=5)
        a.started_at, a.finished_at = t0, t0 + timedelta(seconds=30)
        a.save(update_fields=["started_at", "finished_at"])
        b.started_at, b.finished_at = t0 + timedelta(seconds=10), t0 + timedelta(seconds=90)
        b.save(update_fields=["started_at", "finished_at"])
        for r, status in ((a, EnvelopeStatus.FOUND_ISSUES), (b, EnvelopeStatus.FAILED)):
            emit_run_notification(r, _classify(r, status))

        ctx = Notification.objects.get(recipient=member_user, event_type="job_batch.finished").context
        assert ctx["duration_seconds"] == 90.0  # t0 → t0+90s

    def test_a_question_sibling_completes_the_batch_and_is_counted(self, member_user, email_binding):
        runs = _make_run_batch(
            member_user, statuses=[RunStatus.WAITING_INPUT, RunStatus.SUCCESSFUL, RunStatus.SUCCESSFUL]
        )
        statuses = [EnvelopeStatus.NEEDS_INPUT, EnvelopeStatus.FOUND_ISSUES, EnvelopeStatus.ALL_CLEAR]
        for run, status in zip(runs, statuses, strict=True):
            self._finish(run)
            emit_run_notification(run, _classify(run, status))

        rollup = Notification.objects.get(recipient=member_user, event_type="job_batch.finished")
        assert rollup.context["needs_input_count"] == 1
        assert rollup.context["notable_count"] == 2
        assert rollup.body == (
            "1 found issues, 1 waiting for input, 0 need attention, 0 failed, 1 all-clear (of 3 runs)."
        )

    def test_webhook_batch_subject_names_repos_and_truncates(self, member_user, email_binding):
        """A webhook/API batch has no name or owner in its subject, so it names the repos, truncating
        past three with 'and N more'."""
        runs = _make_run_batch(
            member_user, statuses=[RunStatus.SUCCESSFUL] * 4, repos=["acme/a", "acme/b", "acme/c", "acme/d"]
        )
        for r in runs:
            self._finish(r)
            emit_run_notification(r, _classify(r, EnvelopeStatus.FAILED))
        subject = Notification.objects.get(recipient=member_user, event_type="job_batch.finished").subject
        assert "acme/a, acme/b, acme/c and 1 more" in subject


@pytest.mark.django_db
class TestNotificationPolicy:
    def test_all_clear_writes_nothing(self, member_user):
        session = _session(user=member_user)
        run, envelope = _classified_run(session, status=EnvelopeStatus.ALL_CLEAR, count=0, user=member_user)
        emit_run_notification(run, envelope)
        assert Notification.objects.filter(recipient=member_user).count() == 0

    @pytest.mark.parametrize(
        "status", [EnvelopeStatus.FOUND_ISSUES, EnvelopeStatus.NEEDS_ATTENTION, EnvelopeStatus.FAILED]
    )
    def test_notify_worthy_writes_bell_and_channels(self, member_user, email_binding, status):
        session = _session(user=member_user)
        run, envelope = _classified_run(session, status=status, user=member_user)
        emit_run_notification(run, envelope)
        assert Notification.objects.filter(recipient=member_user, event_type="job.finished").count() == 1
        assert NotificationDelivery.objects.filter(channel_type=ChannelType.EMAIL).count() == 1

    def test_muted_run_is_fully_silent(self, member_user, email_binding):
        session = _session(user=member_user)
        run, envelope = _classified_run(session, status=EnvelopeStatus.FOUND_ISSUES, muted=True, user=member_user)
        emit_run_notification(run, envelope)
        assert Notification.objects.filter(recipient=member_user).count() == 0

    def test_muted_schedule_suppressed_and_run_override_unmutes(self, member_user, run_schedule):
        run_schedule.muted = True
        run_schedule.save(update_fields=["muted"])
        session = _session(origin=SessionOrigin.SCHEDULE, thread_id=str(uuid.uuid4()), scheduled_job=run_schedule)
        run, envelope = _classified_run(
            session, status=EnvelopeStatus.FAILED, trigger_type=SessionOrigin.SCHEDULE, user=member_user
        )
        emit_run_notification(run, envelope)
        assert Notification.objects.filter(recipient=member_user).count() == 0

        session2 = _session(origin=SessionOrigin.SCHEDULE, thread_id=str(uuid.uuid4()), scheduled_job=run_schedule)
        run2, envelope2 = _classified_run(
            session2, status=EnvelopeStatus.FAILED, trigger_type=SessionOrigin.SCHEDULE, user=member_user, muted=False
        )
        emit_run_notification(run2, envelope2)
        assert Notification.objects.filter(recipient=member_user).count() == 1

    def test_stale_run_outside_window_suppressed(self, member_user, email_binding):
        from datetime import timedelta

        session = _session(user=member_user)
        run, envelope = _classified_run(
            session,
            status=EnvelopeStatus.FAILED,
            user=member_user,
            finished_at=timezone.now() - RECLASSIFY_MAX_AGE - timedelta(hours=1),
        )
        emit_run_notification(run, envelope)
        assert Notification.objects.filter(recipient=member_user).count() == 0

    def test_webhook_run_notifies_run_user_on_notify_worthy(self, member_user, email_binding):
        session = _session(origin=SessionOrigin.ISSUE_WEBHOOK, thread_id=str(uuid.uuid4()), user=member_user)
        run, envelope = _classified_run(
            session, status=EnvelopeStatus.FOUND_ISSUES, trigger_type=SessionOrigin.ISSUE_WEBHOOK, user=member_user
        )
        emit_run_notification(run, envelope)
        assert Notification.objects.filter(recipient=member_user).count() == 1

    def test_webhook_run_without_recipient_logs_and_drops(self, caplog):
        """A webhook run whose external actor has no DAIV account resolves no recipient. Rather than
        drop it silently, the emit path logs a warning (matching the batch path) and writes nothing."""
        session = _session(origin=SessionOrigin.ISSUE_WEBHOOK, thread_id=str(uuid.uuid4()))
        run, envelope = _classified_run(
            session, status=EnvelopeStatus.FOUND_ISSUES, trigger_type=SessionOrigin.ISSUE_WEBHOOK, user=None
        )
        with caplog.at_level(logging.WARNING, logger="daiv.notifications"):
            emit_run_notification(run, envelope)
        assert Notification.objects.count() == 0
        assert any("no resolvable recipient" in rec.message for rec in caplog.records)

    @pytest.mark.parametrize(
        ("status", "tone", "label"),
        [
            (EnvelopeStatus.FOUND_ISSUES, "warning", "Found issues"),
            (EnvelopeStatus.NEEDS_ATTENTION, "warning", "Needs attention"),
            (EnvelopeStatus.FAILED, "failure", "Failed"),
        ],
    )
    def test_per_run_pill_tone_follows_envelope_not_run_status(self, member_user, email_binding, status, tone, label):
        """The pill/attachment tone is driven by the envelope, never the run's own success: a
        found-issues run finishes successfully (is_successful True) yet must not render green."""
        session = _session(user=member_user)
        run, envelope = _classified_run(session, status=status, user=member_user)
        emit_run_notification(run, envelope)
        ctx = Notification.objects.get(recipient=member_user, event_type="job.finished").context
        assert ctx["status_tone"] == tone
        assert ctx["status_label"] == label
        assert ctx["is_successful"] is True  # run succeeded; the tone still is not green

    def test_notification_context_carries_run_metadata(self, member_user, run_schedule):
        from decimal import Decimal

        session = _session(origin=SessionOrigin.SCHEDULE, thread_id=str(uuid.uuid4()), scheduled_job=run_schedule)
        run, envelope = _classified_run(
            session,
            status=EnvelopeStatus.FOUND_ISSUES,
            trigger_type=SessionOrigin.SCHEDULE,
            user=member_user,
            repo_id="acme/app",
            input_tokens=100,
            output_tokens=200,
            total_tokens=300,
            cost_usd=Decimal("0.05"),
        )
        emit_run_notification(run, envelope)

        n = Notification.objects.get(recipient=member_user, event_type="schedule.finished")
        assert n.context["repo_id"] == "acme/app"
        assert n.context["status"] == RunStatus.SUCCESSFUL
        assert n.context["input_tokens"] == 100
        assert n.context["output_tokens"] == 200
        assert n.context["total_tokens"] == 300
        assert n.context["cost_usd"] == 0.05

    def test_idempotent_second_emit_is_deduped(self, member_user, caplog):
        session = _session(user=member_user)
        run, envelope = _classified_run(session, status=EnvelopeStatus.FAILED, user=member_user)
        emit_run_notification(run, envelope)
        with caplog.at_level(logging.DEBUG, logger="daiv.notifications"):
            emit_run_notification(run, envelope)
        assert Notification.objects.filter(recipient=member_user, event_type="job.finished").count() == 1

    def test_integrity_error_without_existing_row_is_logged_as_unexpected(self, member_user, email_binding, caplog):
        """An IntegrityError that is NOT the benign dedup race (no row exists after it) is a real bug
        and must surface at ERROR, not be swallowed as 'already delivered'."""
        from django.db import IntegrityError

        session = _session(user=member_user)
        run, envelope = _classified_run(session, status=EnvelopeStatus.FAILED, user=member_user)
        with (
            patch("notifications.run_notifiers.notify", side_effect=IntegrityError("boom")),
            patch("notifications.run_notifiers.notification_exists", return_value=False),
            caplog.at_level(logging.ERROR, logger="daiv.notifications"),
        ):
            emit_run_notification(run, envelope)
        assert any("Unexpected IntegrityError" in rec.message for rec in caplog.records)


@pytest.mark.django_db
class TestClassifierReasonInContext:
    """The classifier's summary and findings are what tell a recipient why they were paged, so they
    must reach the stored context every channel renders from."""

    def _emit(self, member_user, *, status=EnvelopeStatus.FOUND_ISSUES, summary="s", actionable=()):
        session = _session(user=member_user)
        run = _run(session, user=member_user, finished_at=timezone.now())
        envelope = RunEnvelope.objects.create(run=run, status=status, summary=summary, actionable=list(actionable))
        emit_run_notification(run, envelope)
        return Notification.objects.get(recipient=member_user, event_type="job.finished")

    @staticmethod
    def _items(n, *, fix_prompt=None):
        items = []
        for i in range(n):
            item = {"id": str(i), "kind": "bug", "label": f"label {i}", "ref": f"app/f{i}.py", "schema_version": 1}
            if fix_prompt:
                item["fix_prompt"] = fix_prompt
            items.append(item)
        return items

    def test_summary_is_its_own_key_not_just_the_body(self, member_user, email_binding):
        # body falls back to the subject when the summary is blank, so a channel cannot recover
        # "there was no summary" from body alone.
        notification = self._emit(member_user, summary="Two flaky tests in the auth suite")
        assert notification.context["summary"] == "Two flaky tests in the auth suite"
        assert notification.body == "Two flaky tests in the auth suite"

    def test_blank_summary_leaves_the_key_empty_while_body_falls_back(self, member_user, email_binding):
        notification = self._emit(member_user, status=EnvelopeStatus.NEEDS_ATTENTION, summary="")
        assert notification.context["summary"] == ""
        assert notification.body == notification.subject

    def test_findings_travel_with_the_notification(self, member_user, email_binding):
        notification = self._emit(member_user, actionable=self._items(2))
        assert notification.context["actionable"] == [
            {"kind": "bug", "label": "label 0", "ref": "app/f0.py"},
            {"kind": "bug", "label": "label 1", "ref": "app/f1.py"},
        ]
        assert notification.context["actionable_overflow"] == 0

    def test_long_finding_lists_are_trimmed_with_an_overflow_count(self, member_user, email_binding):
        notification = self._emit(member_user, actionable=self._items(ACTIONABLE_CONTEXT_LIMIT + 3))
        assert len(notification.context["actionable"]) == ACTIONABLE_CONTEXT_LIMIT
        assert notification.context["actionable_overflow"] == 3

    def test_a_null_slot_travels_empty_rather_than_as_the_word_none(self, member_user, email_binding):
        item = {"id": "0", "kind": None, "label": "orphaned finding", "ref": None, "schema_version": 1}
        notification = self._emit(member_user, actionable=[item])
        assert notification.context["actionable"] == [{"kind": "", "label": "orphaned finding", "ref": ""}]

    def test_an_exactly_full_finding_list_reports_no_overflow(self, member_user, email_binding):
        notification = self._emit(member_user, actionable=self._items(ACTIONABLE_CONTEXT_LIMIT))
        assert len(notification.context["actionable"]) == ACTIONABLE_CONTEXT_LIMIT
        assert notification.context["actionable_overflow"] == 0

    def test_fix_prompt_never_leaves_the_envelope(self, member_user, email_binding):
        notification = self._emit(member_user, actionable=self._items(1, fix_prompt="rewrite the fixture"))
        assert notification.context["actionable"][0].keys() == {"kind", "label", "ref"}

    @pytest.mark.parametrize("status", [EnvelopeStatus.NEEDS_ATTENTION, EnvelopeStatus.FAILED])
    def test_finding_free_statuses_carry_an_empty_list(self, member_user, email_binding, status):
        notification = self._emit(member_user, status=status)
        assert notification.context["actionable"] == []
        assert notification.context["actionable_overflow"] == 0


def _merge_request(n: int, repo_id: str = "x/y") -> dict:
    return {"repo_id": repo_id, "merge_request_id": n, "web_url": _mr_url(n, repo_id)}


def _mr_url(n: int, repo_id: str = "x/y") -> str:
    return f"https://git/{repo_id}/-/merge_requests/{n}"


@pytest.mark.django_db
class TestMergeRequestUrlsInContext:
    """The session's merge requests travel with a notification about it, so a channel can link them; each recipient
    gets only those on repositories it can read."""

    def _emit(self, member_user, *earlier_runs_merge_requests, merge_requests=(), **run_fields):
        session = _session(user=member_user)
        for recorded in earlier_runs_merge_requests:
            _run(session, merge_requests=recorded)
        run, envelope = _classified_run(session, user=member_user, merge_requests=list(merge_requests), **run_fields)
        emit_run_notification(run, envelope)
        return Notification.objects.get(recipient=member_user, event_type="job.finished").context

    def test_the_merge_request_a_run_of_the_session_recorded_travels(self, member_user, email_binding):
        grant_read_access(member_user, "x/y")

        ctx = self._emit(member_user, [_merge_request(3)])

        assert ctx["merge_request_urls"] == [_mr_url(3)]
        assert ctx["merge_request_urls_overflow"] == 0

    def test_each_merge_request_travels_once_newest_run_first(self, member_user, email_binding):
        grant_read_access(member_user, "x/y")
        grant_read_access(member_user, "x/extra")

        ctx = self._emit(
            member_user,
            [_merge_request(5), _merge_request(3)],
            merge_requests=[_merge_request(3), _merge_request(1, "x/extra")],
        )

        assert ctx["merge_request_urls"] == [_mr_url(3), _mr_url(1, "x/extra"), _mr_url(5)]

    def test_past_the_cap_the_rest_are_counted(self, member_user, email_binding):
        grant_read_access(member_user, "x/y")

        ctx = self._emit(
            member_user, merge_requests=[_merge_request(n) for n in range(MERGE_REQUEST_URLS_CONTEXT_LIMIT + 2)]
        )

        assert ctx["merge_request_urls"] == [_mr_url(n) for n in range(MERGE_REQUEST_URLS_CONTEXT_LIMIT)]
        assert ctx["merge_request_urls_overflow"] == 2

    def test_a_legacy_runs_single_merge_request_url_travels(self, member_user, email_binding):
        grant_read_access(member_user, "x/y")

        ctx = self._emit(member_user, merge_request_web_url=_mr_url(9))

        assert ctx["merge_request_urls"] == [_mr_url(9)]

    def test_a_session_without_merge_requests_carries_none_and_checks_no_access(self, member_user, email_binding):
        with patch("notifications.run_notifiers.viewable_repo_ids") as viewable:
            ctx = self._emit(member_user)

        viewable.assert_not_called()
        assert "merge_request_urls" not in ctx

    def test_a_recipient_who_reads_none_of_the_repositories_gets_none(self, member_user, email_binding):
        grant_read_access(member_user, "x/other")

        ctx = self._emit(member_user, [_merge_request(3)], merge_requests=[_merge_request(1, "x/mod")])

        assert "merge_request_urls" not in ctx

    def test_a_failed_read_check_still_notifies_without_the_urls(self, member_user, email_binding, caplog):
        with (
            patch("notifications.run_notifiers.viewable_repo_ids", side_effect=ConnectionError("redis down")),
            caplog.at_level(logging.ERROR, logger="daiv.notifications"),
        ):
            ctx = self._emit(member_user, [_merge_request(3)])

        assert "merge_request_urls" not in ctx
        assert f"recipient pk={member_user.pk}" in caplog.text

    def test_a_failed_read_of_the_sessions_merge_requests_still_notifies(self, member_user, email_binding, caplog):
        grant_read_access(member_user, "x/y")
        with (
            patch("sessions.models.Session.merge_request_links", side_effect=RuntimeError("db hiccup")),
            caplog.at_level(logging.ERROR, logger="daiv.notifications"),
        ):
            ctx = self._emit(member_user, [_merge_request(3)])

        assert "merge_request_urls" not in ctx
        assert "Could not read the merge requests of session" in caplog.text

    def test_the_cap_counts_only_merge_requests_the_recipient_can_read(self, member_user, email_binding):
        grant_read_access(member_user, "x/y")
        hidden = [_merge_request(n, "x/hidden") for n in range(3)]
        readable = [_merge_request(n) for n in range(MERGE_REQUEST_URLS_CONTEXT_LIMIT + 1)]

        ctx = self._emit(member_user, hidden, merge_requests=readable)

        assert ctx["merge_request_urls"] == [_mr_url(n) for n in range(MERGE_REQUEST_URLS_CONTEXT_LIMIT)]
        assert ctx["merge_request_urls_overflow"] == 1

    def test_each_schedule_recipient_gets_the_merge_requests_it_can_read(self, member_user, run_schedule):
        subscriber = User.objects.create_user(username="mr_sub", email="mr_sub@test.com", password="x")  # noqa: S106
        run_schedule.subscribers.add(subscriber)
        grant_read_access(member_user, "x/y")
        grant_read_access(member_user, "x/mod")
        grant_read_access(subscriber, "x/y")
        session = _session(origin=SessionOrigin.SCHEDULE, thread_id=str(uuid.uuid4()), scheduled_job=run_schedule)
        run, envelope = _classified_run(
            session,
            trigger_type=SessionOrigin.SCHEDULE,
            user=member_user,
            merge_requests=[_merge_request(3), _merge_request(1, "x/mod")],
        )

        emit_run_notification(run, envelope)

        owner_ctx = Notification.objects.get(recipient=member_user, event_type="schedule.finished").context
        subscriber_ctx = Notification.objects.get(recipient=subscriber, event_type="schedule.finished").context
        assert owner_ctx["merge_request_urls"] == [_mr_url(3), _mr_url(1, "x/mod")]
        assert subscriber_ctx["merge_request_urls"] == [_mr_url(3)]
        assert subscriber_ctx["merge_request_urls_overflow"] == 0

    def test_a_batch_rollup_carries_none(self, member_user, email_binding):
        grant_read_access(member_user, "x/y")
        runs = _make_run_batch(member_user, statuses=[RunStatus.SUCCESSFUL] * 2)
        for run in runs:
            Run.objects.filter(pk=run.pk).update(finished_at=timezone.now(), merge_requests=[_merge_request(1)])
            run.refresh_from_db()
            emit_run_notification(run, _classify(run, EnvelopeStatus.FAILED))

        ctx = Notification.objects.get(recipient=member_user, event_type="job_batch.finished").context
        assert "merge_request_urls" not in ctx


def _publish(n: int, repo_id: str = "x/y", status: str = "opened") -> dict:
    return {
        "status": status,
        "repository": repo_id,
        "merge_request_iid": n,
        "merge_request_web_url": _mr_url(n, repo_id),
    }


@pytest.mark.django_db
class TestReviewUrlInContext:
    """The merge request a finished run's email leads to. Every other channel keeps the session's link."""

    PUBLISHED = {"publish_status": "opened", "merge_request_iid": 1, "merge_request_web_url": _mr_url(1)}

    def _emit(self, member_user, *, status=EnvelopeStatus.NEEDS_ATTENTION, **run_fields):
        run, envelope = _classified_run(
            _session(user=member_user), user=member_user, status=status, **(self.PUBLISHED | run_fields)
        )
        emit_run_notification(run, envelope)
        return Notification.objects.get(recipient=member_user, event_type="job.finished")

    @pytest.mark.parametrize("publish_status", ["opened", "pushed"])
    def test_the_one_merge_request_the_run_published_travels(self, member_user, email_binding, publish_status):
        grant_read_access(member_user, "x/y")

        notification = self._emit(member_user, publish_status=publish_status)

        assert notification.context["review_url"] == _mr_url(1)
        assert notification.link_url == reverse("session_detail", kwargs={"thread_id": "thread-run-1"})

    def test_one_published_outside_the_main_repository_travels(self, member_user, email_binding):
        grant_read_access(member_user, "x/extra")

        notification = self._emit(member_user, publish_status="", repo_publishes=[_publish(4, "x/extra")])

        assert notification.context["review_url"] == _mr_url(4, "x/extra")

    @pytest.mark.parametrize(
        "run_fields",
        [
            {"publish_status": ""},
            {"merge_request_web_url": ""},
            {"repo_publishes": [_publish(2)]},
            {"repo_publishes": [_publish(2, status="failed")]},
            {"question": {"questions": []}},
        ],
        ids=["published-nothing", "no-address", "several", "one-failed", "asked"],
    )
    def test_a_run_without_exactly_one_to_review_carries_none(self, member_user, email_binding, run_fields):
        grant_read_access(member_user, "x/y")

        assert "review_url" not in self._emit(member_user, **run_fields).context

    @pytest.mark.parametrize("status", [EnvelopeStatus.NEEDS_INPUT, EnvelopeStatus.FAILED])
    def test_a_run_that_waits_or_failed_carries_none(self, member_user, email_binding, status):
        grant_read_access(member_user, "x/y")

        assert "review_url" not in self._emit(member_user, status=status).context

    def test_a_recipient_who_cannot_read_the_repository_never_sees_the_address(self, member_user, email_binding):
        notification = self._emit(member_user)

        assert _mr_url(1) not in json.dumps(notification.context)
        context = {"notification": notification, "link_absolute_url": "https://daiv.example/s/"}
        for extension in ("html", "txt"):
            assert _mr_url(1) not in render_to_string(f"notifications/emails/notification.{extension}", context)

    def test_a_failed_read_check_still_notifies_without_it(self, member_user, email_binding):
        grant_read_access(member_user, "x/y")
        with patch("notifications.run_notifiers.viewable_repo_ids", side_effect=ConnectionError("redis down")):
            assert "review_url" not in self._emit(member_user).context

    def test_each_schedule_recipient_gets_it_only_when_it_can_read_it(self, member_user, run_schedule):
        subscriber = User.objects.create_user(username="mr_sub", email="mr_sub@test.com", password="x")  # noqa: S106
        run_schedule.subscribers.add(subscriber)
        grant_read_access(member_user, "x/y")
        session = _session(origin=SessionOrigin.SCHEDULE, thread_id=str(uuid.uuid4()), scheduled_job=run_schedule)
        run, envelope = _classified_run(
            session, trigger_type=SessionOrigin.SCHEDULE, user=member_user, **self.PUBLISHED
        )

        emit_run_notification(run, envelope)

        sent = Notification.objects.filter(event_type="schedule.finished")
        assert sent.get(recipient=member_user).context["review_url"] == _mr_url(1)
        assert "review_url" not in sent.get(recipient=subscriber).context

    def test_rocket_chat_and_telegram_say_the_same_with_and_without_it(self, member_user, email_binding):
        grant_read_access(member_user, "x/y")
        notification = self._emit(member_user)
        with_it = [rocketchat.render(notification), telegram.render(notification)]
        del notification.context["review_url"]

        assert with_it == [rocketchat.render(notification), telegram.render(notification)]

    def test_a_batch_rollup_carries_none(self, member_user, email_binding):
        for repo in ("acme/repo0", "acme/repo1"):
            grant_read_access(member_user, repo)
        for run in _make_run_batch(member_user, statuses=[RunStatus.SUCCESSFUL] * 2):
            Run.objects.filter(pk=run.pk).update(finished_at=timezone.now(), **self.PUBLISHED)
            run.refresh_from_db()
            emit_run_notification(run, _classify(run, EnvelopeStatus.NEEDS_ATTENTION))

        assert "review_url" not in Notification.objects.get(event_type="job_batch.finished").context


@pytest.mark.django_db
class TestBatchNotableRuns:
    """A rollup says how many runs need a look; these rows say which ones and why. One row per run,
    not per finding — nesting a 20-repo batch's findings would cap away most of them."""

    def _rollup(self, member_user, pairs, *, event_type="job_batch.finished"):
        """Classify one sibling per (status, summary) pair and return the emitted context."""
        runs = _make_run_batch(member_user, statuses=[RunStatus.SUCCESSFUL] * len(pairs))
        for run, (status, summary) in zip(runs, pairs, strict=True):
            run.finished_at = timezone.now()
            run.save(update_fields=["finished_at"])
            envelope = _classify(run, status, summary=summary)
            emit_run_notification(run, envelope)
        return Notification.objects.get(recipient=member_user, event_type=event_type).context

    def test_each_notable_sibling_contributes_its_repo_and_summary(self, member_user, email_binding):
        ctx = self._rollup(
            member_user,
            [(EnvelopeStatus.FAILED, "migration 0042 errored"), (EnvelopeStatus.ALL_CLEAR, "nothing to report")],
        )
        assert ctx["notable_runs"] == [{"kind": "Failed", "label": "acme/repo0", "ref": "migration 0042 errored"}]
        assert ctx["notable_runs_overflow"] == 0

    def test_all_clear_siblings_are_left_out(self, member_user, email_binding):
        ctx = self._rollup(
            member_user, [(EnvelopeStatus.NEEDS_ATTENTION, "drifted"), (EnvelopeStatus.ALL_CLEAR, "clean")]
        )
        assert [row["kind"] for row in ctx["notable_runs"]] == ["Needs attention"]

    @pytest.mark.parametrize("status", sorted(NOTIFY_WORTHY_STATUSES))
    def test_every_notify_worthy_status_counts_toward_the_rollup(self, member_user, email_binding, status):
        """A status the batch aggregate misses leaves ``notable`` at zero and the whole batch is
        dismissed as clean — no rollup, no error."""
        ctx = self._rollup(member_user, [(status, "s"), (EnvelopeStatus.ALL_CLEAR, "clean")])
        assert ctx["notable_count"] == 1

    def test_rows_are_ordered_worst_first(self, member_user, email_binding):
        ctx = self._rollup(
            member_user,
            [
                (EnvelopeStatus.NEEDS_ATTENTION, "n"),
                (EnvelopeStatus.FAILED, "f"),
                (EnvelopeStatus.ALL_CLEAR, "c"),
                (EnvelopeStatus.FOUND_ISSUES, "i"),
            ],
        )
        assert [row["kind"] for row in ctx["notable_runs"]] == ["Failed", "Found issues", "Needs attention"]

    def test_the_cap_keeps_the_worst_rows_and_counts_the_rest(self, member_user, email_binding):
        # The failure is created *first*, so the batch's own newest-first ordering buries it below
        # every needs-attention sibling: only the severity sort can lift it back inside the cap.
        pairs = [(EnvelopeStatus.FAILED, "the one that matters")]
        pairs += [(EnvelopeStatus.NEEDS_ATTENTION, f"n{i}") for i in range(NOTABLE_RUNS_CONTEXT_LIMIT + 2)]
        ctx = self._rollup(member_user, pairs)

        assert len(ctx["notable_runs"]) == NOTABLE_RUNS_CONTEXT_LIMIT
        assert ctx["notable_runs_overflow"] == 3
        assert [row["kind"] for row in ctx["notable_runs"]] == ["Failed"] + ["Needs attention"] * 4
        assert ctx["notable_runs"][0] == {"kind": "Failed", "label": "acme/repo0", "ref": "the one that matters"}

    def test_a_sibling_with_no_summary_still_names_its_repo(self, member_user, email_binding):
        ctx = self._rollup(member_user, [(EnvelopeStatus.FAILED, ""), (EnvelopeStatus.ALL_CLEAR, "clean")])
        assert ctx["notable_runs"] == [{"kind": "Failed", "label": "acme/repo0", "ref": ""}]

    def test_a_question_row_sits_below_failures_on_one_line(self, member_user, email_binding):
        ctx = self._rollup(
            member_user,
            [
                (EnvelopeStatus.FOUND_ISSUES, "i"),
                (EnvelopeStatus.NEEDS_INPUT, "Database: Which engine?\nDeadline: When is it due?"),
                (EnvelopeStatus.FAILED, "f"),
            ],
        )
        assert [row["kind"] for row in ctx["notable_runs"]] == ["Failed", "Needs input", "Found issues"]
        assert ctx["notable_runs"][1]["ref"] == "Database: Which engine? Deadline: When is it due?"

    def test_a_single_run_batch_carries_findings_not_notable_rows(self, member_user, email_binding):
        """total == 1 falls through to the per-run path, which has the full findings list instead."""
        ctx = self._rollup(member_user, [(EnvelopeStatus.FOUND_ISSUES, "one repo")], event_type="job.finished")
        assert "notable_runs" not in ctx
        assert ctx["actionable"] == [{"kind": "bug", "label": "x", "ref": "y"}]


@pytest.mark.django_db
class TestRunFanoutToSubscribers:
    """Single-run schedule notifications fan out to owner + subscribers."""

    def test_owner_plus_two_subscribers_each_get_one_notification(self, member_user, run_schedule):
        sub1 = User.objects.create_user(username="sub1", email="sub1@test.com", password="x")  # noqa: S106
        sub2 = User.objects.create_user(username="sub2", email="sub2@test.com", password="x")  # noqa: S106
        run_schedule.subscribers.add(sub1, sub2)

        session = _session(origin=SessionOrigin.SCHEDULE, thread_id=str(uuid.uuid4()), scheduled_job=run_schedule)
        run, envelope = _classified_run(
            session, status=EnvelopeStatus.FOUND_ISSUES, trigger_type=SessionOrigin.SCHEDULE, user=member_user
        )
        emit_run_notification(run, envelope)

        assert Notification.objects.filter(recipient=member_user).count() == 1
        assert Notification.objects.filter(recipient=sub1).count() == 1
        assert Notification.objects.filter(recipient=sub2).count() == 1

    def test_owner_accidentally_in_subscribers_still_one_notification(self, member_user, run_schedule):
        run_schedule.subscribers.add(member_user)
        session = _session(origin=SessionOrigin.SCHEDULE, thread_id=str(uuid.uuid4()), scheduled_job=run_schedule)
        run, envelope = _classified_run(
            session, status=EnvelopeStatus.FOUND_ISSUES, trigger_type=SessionOrigin.SCHEDULE, user=member_user
        )
        emit_run_notification(run, envelope)
        assert Notification.objects.filter(recipient=member_user).count() == 1

    def test_one_recipient_failure_does_not_block_others(self, member_user, run_schedule, mocker):
        from notifications.services import notify as real_notify

        sub1 = User.objects.create_user(username="fsub1", email="fsub1@test.com", password="x")  # noqa: S106
        sub2 = User.objects.create_user(username="fsub2", email="fsub2@test.com", password="x")  # noqa: S106
        run_schedule.subscribers.add(sub1, sub2)

        def flaky_notify(*, recipient, **kwargs):
            if recipient.pk == sub1.pk:
                raise RuntimeError("boom")
            return real_notify(recipient=recipient, **kwargs)

        mocker.patch("notifications.run_notifiers.notify", side_effect=flaky_notify)

        session = _session(origin=SessionOrigin.SCHEDULE, thread_id=str(uuid.uuid4()), scheduled_job=run_schedule)
        run, envelope = _classified_run(
            session, status=EnvelopeStatus.FOUND_ISSUES, trigger_type=SessionOrigin.SCHEDULE, user=member_user
        )
        emit_run_notification(run, envelope)

        assert Notification.objects.filter(recipient=member_user).count() == 1
        assert Notification.objects.filter(recipient=sub1).count() == 0
        assert Notification.objects.filter(recipient=sub2).count() == 1


@pytest.mark.django_db
class TestRunsACiFailureWoke:
    """Every run a CI failure woke tells its owner how it ended, all-clear included (FR-018, SC-007)."""

    EXPLANATION = "The failure is a flaky auth step, not the change; I pushed nothing."

    def _ci_run(self, user, *, status=EnvelopeStatus.ALL_CLEAR, trigger_type=SessionOrigin.PIPELINE_WEBHOOK, **kwargs):
        session = _session(origin=trigger_type, thread_id=str(uuid.uuid4()), user=user, **kwargs.pop("session", {}))
        run, envelope = _classified_run(
            session, status=status, count=0, summary=self.EXPLANATION, trigger_type=trigger_type, user=user, **kwargs
        )
        make_event(session, EventKind.CI_FAILED, run=run, state=EventState.HANDLED, wake=True)
        return run, envelope

    def test_an_all_clear_fix_notifies_its_owner_with_the_explanation(self, member_user, email_binding):
        emit_run_notification(*self._ci_run(member_user))

        notification = Notification.objects.get(recipient=member_user, event_type="job.finished")
        assert (notification.subject, notification.body) == ("Agent run on x/y finished", self.EXPLANATION)
        assert notification.context["status_tone"] == "success"
        assert NotificationDelivery.objects.filter(channel_type=ChannelType.EMAIL).count() == 1

    def test_a_question_on_a_run_a_mention_also_woke_notifies(self, member_user, email_binding):
        emit_run_notification(
            *self._ci_run(member_user, status=EnvelopeStatus.NEEDS_INPUT, trigger_type=SessionOrigin.MR_WEBHOOK)
        )

        assert Notification.objects.filter(recipient=member_user).count() == 1

    def test_a_schedules_all_clear_fix_has_its_own_subject(self, member_user, run_schedule):
        emit_run_notification(*self._ci_run(member_user, session={"scheduled_job": run_schedule}))

        notification = Notification.objects.get(recipient=member_user, event_type="schedule.finished")
        assert notification.subject == f"'run-schedule' finished on x/y — {run_schedule.user}"

    def test_a_muted_run_stays_silent(self, member_user, email_binding):
        emit_run_notification(*self._ci_run(member_user, muted=True))

        assert Notification.objects.count() == 0


QUESTION_LINES = "Database: Which database engine should the project move to?"


@pytest.mark.django_db
class TestNeedsInputNotification:
    def test_prompt_driven_question_notifies_with_the_question_lines(self, member_user, email_binding):
        session = _session(user=member_user)
        run, envelope = _classified_run(
            session, status=EnvelopeStatus.NEEDS_INPUT, summary=QUESTION_LINES, user=member_user
        )
        emit_run_notification(run, envelope)

        notification = Notification.objects.get(recipient=member_user, event_type="job.finished")
        assert notification.subject == "Agent run on x/y is waiting for your answer"
        assert notification.body == QUESTION_LINES
        assert notification.context["status_tone"] == "warning"
        assert notification.context["status_label"] == "Needs input"
        assert NotificationDelivery.objects.filter(channel_type=ChannelType.EMAIL).count() == 1

    def test_schedule_question_has_its_own_subject(self, member_user, run_schedule):
        session = _session(origin=SessionOrigin.SCHEDULE, thread_id=str(uuid.uuid4()), scheduled_job=run_schedule)
        run, envelope = _classified_run(
            session, status=EnvelopeStatus.NEEDS_INPUT, trigger_type=SessionOrigin.SCHEDULE, user=member_user
        )
        emit_run_notification(run, envelope)

        notification = Notification.objects.get(recipient=member_user, event_type="schedule.finished")
        assert notification.subject == f"'run-schedule' is waiting for an answer on x/y — {run_schedule.user}"

    @pytest.mark.parametrize("origin", sorted(SessionOrigin.webhooks()))
    def test_webhook_question_sends_nothing(self, member_user, email_binding, origin):
        session = _session(origin=origin, thread_id=str(uuid.uuid4()), user=member_user)
        run, envelope = _classified_run(
            session, status=EnvelopeStatus.NEEDS_INPUT, trigger_type=origin, user=member_user
        )
        emit_run_notification(run, envelope)
        assert Notification.objects.count() == 0

    def test_webhook_question_without_a_daiv_user_is_silent_not_a_dropped_delivery(self, caplog):
        session = _session(origin=SessionOrigin.ISSUE_WEBHOOK, thread_id=str(uuid.uuid4()))
        run, envelope = _classified_run(
            session, status=EnvelopeStatus.NEEDS_INPUT, trigger_type=SessionOrigin.ISSUE_WEBHOOK, user=None
        )
        with caplog.at_level(logging.WARNING, logger="daiv.notifications"):
            emit_run_notification(run, envelope)
        assert Notification.objects.count() == 0
        assert "no resolvable recipient" not in caplog.text

    def test_a_second_question_on_the_same_thread_notifies_again(self, member_user, email_binding):
        session = _session(user=member_user)
        for _ in range(2):
            run, envelope = _classified_run(session, status=EnvelopeStatus.NEEDS_INPUT, user=member_user)
            emit_run_notification(run, envelope)
        assert Notification.objects.filter(recipient=member_user, event_type="job.finished").count() == 2


RT_REPO = "acme/infra"
RT_WHY = "No subscriber of acme/infra can read it, so every admin got this. Add a subscriber on RT's page."


def _account_run(account, *, status=EnvelopeStatus.FAILED, summary="Disk is full", findings=0, scheduled_job=None):
    origin = SessionOrigin.SCHEDULE if scheduled_job else SessionOrigin.API_JOB
    session = _session(
        origin=origin, thread_id=str(uuid.uuid4()), repo_id=RT_REPO, user=account, scheduled_job=scheduled_job
    )
    run = _run(session, trigger_type=origin, repo_id=RT_REPO, user=account, finished_at=timezone.now())
    actionable = [{"id": str(i), "kind": "bug", "label": "x", "ref": "y", "schema_version": 1} for i in range(findings)]
    return run, RunEnvelope.objects.create(run=run, status=status, summary=summary, actionable=actionable)


def _recipients(**filters) -> set[str]:
    return set(Notification.objects.filter(**filters).values_list("recipient__username", flat=True))


def _person(username: str, repo_id: str, level: str) -> User:
    person = User.objects.create_user(username=username, email=f"{username}@test.com")
    SocialAccount.objects.create(user=person, provider="gitlab", uid=f"uid-{username}")
    RepositoryAccess.objects.create(
        provider="gitlab",
        uid=f"uid-{username}",
        username=username,
        repo_id=repo_id,
        access_level=level,
        synced_at=timezone.now(),
    )
    return person


@pytest.mark.django_db
class TestServiceAccountRuns:
    def test_every_active_admin_hears_the_accounts_run_and_nobody_else(self, service_account, admins, member_user):
        emit_run_notification(*_account_run(service_account))

        assert _recipients(event_type=EventType.JOB_FINISHED) == {"admin", "dora"}

    def test_a_muted_run_tells_no_one(self, service_account, admins):
        run, envelope = _account_run(service_account)
        Run.objects.filter(pk=run.pk).update(muted=True)
        run.refresh_from_db()

        emit_run_notification(run, envelope)

        assert not Notification.objects.exists()

    def test_its_recipients_are_its_stored_audience(self, service_account, admins, member_user):
        run, _envelope = _account_run(service_account)
        RunAudience.objects.create(run=run, user=member_user, fallback=False)

        assert resolve_recipients(run) == {member_user.pk: member_user}

    @pytest.mark.parametrize(
        ("status", "findings", "subject"),
        [
            (EnvelopeStatus.NEEDS_INPUT, 0, "RT needs input on acme/infra"),
            (EnvelopeStatus.FAILED, 0, "RT failed on acme/infra"),
            (EnvelopeStatus.FOUND_ISSUES, 2, "RT found 2 issue(s) on acme/infra"),
            (EnvelopeStatus.NEEDS_ATTENTION, 0, "RT needs attention on acme/infra"),
        ],
    )
    def test_the_subject_names_the_account_and_the_repository(self, service_account, admins, status, findings, subject):
        emit_run_notification(*_account_run(service_account, status=status, findings=findings))

        assert list(Notification.objects.values_list("subject", flat=True)) == [subject, subject]

    def test_the_longest_names_are_cut_and_what_happened_kept(self, longest_named, admins):
        run, envelope = _account_run(longest_named, status=EnvelopeStatus.NEEDS_INPUT, summary="")
        run.repo_id = LONGEST_REPO

        emit_run_notification(run, envelope)

        subjects = Notification.objects.values_list("subject", flat=True)
        assert len(subjects) == 2
        for subject in subjects:
            assert len(subject) <= 255
            assert subject.startswith("aaa")
            assert " needs input on acme/rrr" in subject

    def test_the_longest_names_are_cut_for_a_persons_run_in_its_schedules_session(self, longest_named, member_user):
        schedule = ScheduledJob.objects.create(
            user=longest_named,
            name="n" * ScheduledJob._meta.get_field("name").max_length,
            prompt="p",
            repos=[{"repo_id": LONGEST_REPO, "ref": ""}],
        )
        session = _session(
            origin=SessionOrigin.SCHEDULE, repo_id=LONGEST_REPO, user=longest_named, scheduled_job=schedule
        )

        emit_run_notification(
            *_classified_run(
                session, status=EnvelopeStatus.NEEDS_INPUT, summary="", user=member_user, repo_id=LONGEST_REPO
            )
        )

        subject = Notification.objects.get(recipient=member_user).subject
        assert len(subject) <= 255
        assert subject.startswith("'nnn")
        assert " is waiting for an answer on acme/rrr" in subject
        assert " — aaa" in subject

    def test_an_all_clear_a_ci_failure_woke_says_the_account_finished(self, service_account, admins):
        run, envelope = _account_run(service_account, status=EnvelopeStatus.ALL_CLEAR)
        make_event(run.session, EventKind.CI_FAILED, run=run, state=EventState.HANDLED, wake=True)

        emit_run_notification(run, envelope)

        assert list(Notification.objects.values_list("subject", flat=True)) == ["RT finished on acme/infra"] * 2

    def test_the_admin_fallback_is_told_why(self, service_account, admins):
        emit_run_notification(*_account_run(service_account))

        notifications = list(Notification.objects.all())
        assert len(notifications) == 2
        for notification in notifications:
            assert notification.body == f"Disk is full\n\n{RT_WHY}"
            assert notification.context["why"] == RT_WHY

    def test_each_subscriber_is_told_why_and_a_reader_that_answering_needs_write(self, service_account, admins):
        carla, bruno = _person("carla", RT_REPO, "write"), _person("bruno", RT_REPO, "read")
        run, envelope = _account_run(service_account, status=EnvelopeStatus.NEEDS_INPUT, summary="Which branch?")
        RunAudience.objects.bulk_create([RunAudience(run=run, user=p, fallback=False) for p in (carla, bruno)])

        emit_run_notification(run, envelope)

        subscribed = "You get RT's runs on acme/infra because an admin subscribed you."
        read_only = f"{subscribed} You can read this session; answering needs write access."
        bodies = {n.recipient.username: (n.body, n.context["why"]) for n in Notification.objects.all()}
        assert bodies == {
            "carla": (f"Which branch?\n\n{subscribed}", subscribed),
            "bruno": (f"Which branch?\n\n{read_only}", read_only),
        }

    def test_a_run_of_a_schedule_the_account_owns_reaches_its_audience(self, service_account, admins):
        schedule = ScheduledJob.objects.create(
            user=service_account,
            name="nightly",
            prompt="p",
            repos=[{"repo_id": RT_REPO, "ref": ""}],
            frequency=Frequency.DAILY,
            time="12:00",
        )

        emit_run_notification(*_account_run(service_account, scheduled_job=schedule))

        assert _recipients(event_type=EventType.SCHEDULE_FINISHED) == {"admin", "dora"}
        assert set(Notification.objects.values_list("subject", flat=True)) == {"RT failed on acme/infra"}

    def test_a_persons_run_in_the_accounts_schedule_session_reaches_that_person(
        self, service_account, admins, member_user
    ):
        schedule = ScheduledJob.objects.create(
            user=service_account, name="nightly", prompt="p", repos=[{"repo_id": RT_REPO, "ref": ""}]
        )
        session = _session(
            origin=SessionOrigin.SCHEDULE,
            thread_id=str(uuid.uuid4()),
            repo_id=RT_REPO,
            user=service_account,
            scheduled_job=schedule,
        )
        run, envelope = _classified_run(
            session, status=EnvelopeStatus.FAILED, trigger_type=SessionOrigin.CHAT, user=member_user
        )

        emit_run_notification(run, envelope)

        assert _recipients() == {"member"}
        run = Run.objects.select_related("envelope", "session__scheduled_job").get(pk=run.pk)
        with patch("notifications.tasks._notify_classified") as re_emit:
            assert _redrive_run(run) is False
        re_emit.assert_not_called()

    def test_it_reaches_the_audience_stored_at_its_end_not_todays_admins(self, service_account, admins, member_user):
        admin, dora = admins
        run, envelope = _account_run(service_account)
        Run.objects.filter(pk=run.pk).update(status=RunStatus.RUNNING)
        Run.objects.finish(run, RunStatus.FAILED, finished_at=timezone.now())
        User.objects.filter(pk=admin.pk).update(role=Role.MEMBER)
        User.objects.filter(pk=member_user.pk).update(role=Role.ADMIN)

        emit_run_notification(Run.objects.select_related("user", "session").get(pk=run.pk), envelope)

        assert _recipients() == {"admin", "dora"}

    def test_a_service_account_recipient_is_skipped_with_a_warning(self, service_account, admin_user, caplog):
        with caplog.at_level(logging.WARNING, logger="daiv.notifications"):
            deliver_to_recipients(
                [service_account, admin_user],
                source_type="sessions.Run",
                source_id="42",
                event_type=EventType.JOB_FINISHED,
                render=lambda: ("s", "b", {}),
                link_url="/",
                channels=[],
            )

        assert _recipients() == {"admin"}
        assert f"Skipped a notification for sessions.Run=42 to service account pk={service_account.pk}" in caplog.text

    @staticmethod
    def _classify_batch(runs):
        for run in runs:
            Run.objects.filter(pk=run.pk).update(finished_at=timezone.now())
            run.refresh_from_db()
            emit_run_notification(run, _classify(run, EnvelopeStatus.FAILED))

    def test_a_batch_rollup_tells_the_fallback_why_naming_its_repositories(self, service_account, admins):
        runs = _make_run_batch(service_account, statuses=[RunStatus.SUCCESSFUL] * 2, repos=["acme/infra", "acme/web"])

        self._classify_batch(runs)

        why = (
            "No subscriber of acme/infra, acme/web can read them, so every admin got this. Add a subscriber on RT's "
            "page."
        )
        rollups = list(Notification.objects.filter(event_type=EventType.JOB_BATCH_FINISHED))
        assert {rollup.recipient.username for rollup in rollups} == {"admin", "dora"}
        for rollup in rollups:
            assert rollup.subject == "RT's batch: 2/2 need a look — acme/infra, acme/web"
            assert rollup.body == (
                "2 of RT's runs on your repositories: 0 found issues, 0 waiting for input, 0 need attention, "
                f"2 failed, 0 all-clear.\n\n{why}"
            )
            assert rollup.context["why"] == why

    def test_a_batch_of_a_schedule_the_account_owns_names_the_schedule(self, service_account, admins):
        schedule = ScheduledJob.objects.create(
            user=service_account,
            name="nightly",
            prompt="p",
            repos=[{"repo_id": "acme/infra", "ref": ""}, {"repo_id": "acme/web", "ref": ""}],
        )
        runs = _make_run_batch(
            service_account,
            statuses=[RunStatus.SUCCESSFUL] * 2,
            repos=["acme/infra", "acme/web"],
            scheduled_job=schedule,
        )

        self._classify_batch(runs)

        rollups = Notification.objects.filter(event_type=EventType.JOB_BATCH_FINISHED)
        assert {rollup.recipient.username for rollup in rollups} == {"admin", "dora"}
        assert set(rollups.values_list("subject", flat=True)) == {"'nightly' batch: 2/2 need a look — RT"}

    @pytest.mark.parametrize("scheduled", [False, True], ids=["jobs", "schedule"])
    def test_a_rollup_with_the_longest_names_keeps_its_counts(self, longest_named, admins, scheduled):
        repos = [LONGEST_REPO, "acme/web"]
        schedule = ScheduledJob.objects.create(
            user=longest_named,
            name="n" * ScheduledJob._meta.get_field("name").max_length,
            prompt="p",
            repos=[{"repo_id": repo, "ref": ""} for repo in repos],
        )
        runs = _make_run_batch(
            longest_named,
            statuses=[RunStatus.SUCCESSFUL] * 2,
            repos=repos,
            scheduled_job=schedule if scheduled else None,
        )

        self._classify_batch(runs)

        subjects = Notification.objects.filter(event_type=EventType.JOB_BATCH_FINISHED).values_list(
            "subject", flat=True
        )
        assert len(subjects) == 2
        for subject in subjects:
            assert len(subject) <= 255
            assert " batch: 2/2 need a look — " in subject
            assert subject.startswith("'nnn" if scheduled else "aaa")

    def test_a_batch_with_one_audience_stored_sums_up_both_its_runs(self, service_account, admins):
        first, second = _make_run_batch(service_account, statuses=[RunStatus.SUCCESSFUL] * 2)
        RunAudience.objects.bulk_create([RunAudience(run=first, user=admin, fallback=True) for admin in admins])

        self._classify_batch([first, second])

        rollups = Notification.objects.filter(event_type=EventType.JOB_BATCH_FINISHED)
        assert {rollup.recipient.username: rollup.context["total"] for rollup in rollups} == {"admin": 2, "dora": 2}
        assert RunAudience.objects.filter(run=second).count() == 2

    def test_a_batch_rollup_reaches_everyone_who_hears_one_of_its_runs(self, service_account, admins, member_user):
        first, second = _make_run_batch(service_account, statuses=[RunStatus.SUCCESSFUL] * 2)
        RunAudience.objects.create(run=first, user=member_user, fallback=False)
        RunAudience.objects.create(run=second, user=admins[1], fallback=False)

        self._classify_batch([first, second])

        assert _recipients(event_type=EventType.JOB_BATCH_FINISHED) == {"member", "dora"}


@pytest.mark.django_db
class TestServiceAccountBatch:
    """RT's batch: Carla and Bruno subscribe to web-shop, which asks; infra fails and billing-api is all-clear, so
    every admin hears those two."""

    @pytest.fixture
    def batch(self, service_account, admins):
        carla, bruno = _person("carla", "acme/web-shop", "write"), _person("bruno", "acme/web-shop", "read")
        web_shop, infra, billing = _make_run_batch(
            service_account,
            statuses=[RunStatus.SUCCESSFUL] * 3,
            repos=["acme/web-shop", "acme/infra", "acme/billing-api"],
        )
        Run.objects.filter(pk=web_shop.pk).update(input_tokens=10, output_tokens=5, total_tokens=15, cost_usd="0.25")
        Run.objects.filter(pk=infra.pk).update(input_tokens=100, output_tokens=50, total_tokens=150, cost_usd="2")
        RunAudience.objects.bulk_create([
            RunAudience(run=web_shop, user=carla, fallback=False),
            RunAudience(run=web_shop, user=bruno, fallback=False),
            *[RunAudience(run=run, user=admin, fallback=True) for run in (infra, billing) for admin in admins],
        ])
        statuses = {
            web_shop: EnvelopeStatus.NEEDS_INPUT,
            infra: EnvelopeStatus.FAILED,
            billing: EnvelopeStatus.ALL_CLEAR,
        }
        for run, status in statuses.items():
            Run.objects.filter(pk=run.pk).update(finished_at=timezone.now())
            run.refresh_from_db()
            emit_run_notification(run, _classify(run, status, summary=f"{run.repo_id} summary"))
        return web_shop

    def test_each_member_hears_one_rollup_over_their_runs_only(self, batch):
        rollups = {
            n.recipient.username: n for n in Notification.objects.filter(event_type=EventType.JOB_BATCH_FINISHED)
        }

        assert set(rollups) == {"carla", "bruno", "admin", "dora"}
        subscribed = "You get RT's runs on acme/web-shop because an admin subscribed you."
        for name in ("carla", "bruno"):
            rollup = rollups[name]
            assert rollup.subject == "RT's batch: 1/1 need a look — acme/web-shop"
            assert rollup.body == (
                "1 of RT's runs on your repositories: 0 found issues, 1 waiting for input, 0 need attention, "
                f"0 failed, 0 all-clear.\n\n{subscribed}"
            )
            assert [row["label"] for row in rollup.context["notable_runs"]] == ["acme/web-shop"]
            assert (rollup.context["repo_ids"], rollup.context["total"]) == (["acme/web-shop"], 1)
            assert (rollup.context["total_tokens"], rollup.context["cost_usd"]) == (15, 0.25)
        fallback = (
            "No subscriber of acme/billing-api, acme/infra can read them, so every admin got this. Add a subscriber "
            "on RT's page."
        )
        for name in ("admin", "dora"):
            rollup = rollups[name]
            assert rollup.subject == "RT's batch: 1/2 need a look — acme/billing-api, acme/infra"
            assert rollup.body == (
                "2 of RT's runs on your repositories: 0 found issues, 0 waiting for input, 0 need attention, "
                f"1 failed, 1 all-clear.\n\n{fallback}"
            )
            assert [row["label"] for row in rollup.context["notable_runs"]] == ["acme/infra"]
            assert rollup.context["repo_ids"] == ["acme/billing-api", "acme/infra"]
            assert (rollup.context["total_tokens"], rollup.context["cost_usd"]) == (150, 2.0)
        assert len({rollup.source_id for rollup in rollups.values()}) == 1

    def test_a_member_heard_as_subscriber_and_as_fallback_reads_both_lines(self, service_account, admins):
        admin = admins[0]
        web_shop, infra = _make_run_batch(
            service_account, statuses=[RunStatus.SUCCESSFUL] * 2, repos=["acme/web-shop", "acme/infra"]
        )
        RunAudience.objects.bulk_create([
            RunAudience(run=web_shop, user=admin, fallback=False),
            RunAudience(run=infra, user=admin, fallback=True),
        ])
        for run in (web_shop, infra):
            Run.objects.filter(pk=run.pk).update(finished_at=timezone.now())
            run.refresh_from_db()
            emit_run_notification(run, _classify(run, EnvelopeStatus.FAILED))

        rollup = Notification.objects.get(event_type=EventType.JOB_BATCH_FINISHED, recipient=admin)
        why = (
            "You get RT's runs on acme/web-shop because an admin subscribed you. No subscriber of acme/infra can "
            "read it, so every admin got this. Add a subscriber on RT's page."
        )
        assert rollup.body.endswith(f"all-clear.\n\n{why}")
        assert rollup.context["why"] == why

    def test_every_channel_shows_a_member_only_their_repositories_counts_and_spend(self, batch):
        for rollup in Notification.objects.filter(event_type=EventType.JOB_BATCH_FINISHED):
            context = {"notification": rollup, "link_absolute_url": ""}
            rocketchat_text, attachments = rocketchat.render(rollup)
            rendered = " ".join([
                render_to_string("notifications/emails/notification.html", context),
                render_to_string("notifications/emails/notification.txt", context),
                rocketchat_text,
                json.dumps(attachments),
                telegram.render(rollup)[0],
            ])
            web_shop = ["acme/web-shop", "10 in · 5 out", "$0.25"]
            elsewhere = ["acme/infra", "acme/billing-api", "100 in · 50 out", "$2.00"]
            shown, hidden = (
                (web_shop, elsewhere) if rollup.recipient.username in ("carla", "bruno") else (elsewhere, web_shop)
            )
            assert [word for word in shown if word not in rendered] == [], rollup.recipient.username
            assert [word for word in hidden if word in rendered] == [], rollup.recipient.username

    def test_a_member_whose_runs_are_all_clear_gets_no_rollup_and_redrive_expects_none(self, service_account, admins):
        carla = _person("carla", "acme/web-shop", "write")
        web_shop, infra = _make_run_batch(
            service_account, statuses=[RunStatus.SUCCESSFUL] * 2, repos=["acme/web-shop", "acme/infra"]
        )
        RunAudience.objects.create(run=web_shop, user=carla, fallback=False)
        RunAudience.objects.bulk_create([RunAudience(run=infra, user=admin, fallback=True) for admin in admins])
        for run, status in ((web_shop, EnvelopeStatus.ALL_CLEAR), (infra, EnvelopeStatus.FAILED)):
            Run.objects.filter(pk=run.pk).update(finished_at=timezone.now())
            run.refresh_from_db()
            emit_run_notification(run, _classify(run, status))

        assert _recipients(event_type=EventType.JOB_BATCH_FINISHED) == {"admin", "dora"}
        assert set(resolve_batch_recipients(infra, Run.objects.by_batch(infra.batch_id))) == {
            admin.pk for admin in admins
        }
        infra = Run.objects.select_related("envelope", "user", "session").get(pk=infra.pk)
        with patch("notifications.tasks._notify_classified") as re_emit:
            assert _redrive_run(infra) is False
        re_emit.assert_not_called()


PT = shipped("notifications")


def _finished(session, *, status=EnvelopeStatus.FAILED, summary="Disk is full", **fields):
    run = _run(
        session,
        trigger_type=session.origin,
        repo_id=session.repo_id,
        user=session.user,
        finished_at=timezone.now(),
        **fields,
    )
    envelope = RunEnvelope.objects.create(run=run, status=status, summary=summary, actionable=[])
    return Run.objects.select_related("user", "session").get(pk=run.pk), envelope


def _in(user, *, origin=SessionOrigin.API_JOB, **fields):
    return _session(origin=origin, thread_id=str(uuid.uuid4()), repo_id=RT_REPO, user=user, **fields)


@pytest.mark.django_db
class TestReaderLanguage:
    """Each notification is written in its reader's language, recorded on the row."""

    def test_each_admin_reads_an_accounts_run_in_their_own_language(self, service_account, admins):
        admin, dora = admins
        choose_language(admin, "pt")

        with catalog(PT, code="pt"):
            emit_run_notification(*_account_run(service_account))

        portuguese, english = Notification.objects.get(recipient=admin), Notification.objects.get(recipient=dora)
        assert (portuguese.language, english.language) == ("pt", "en")
        assert portuguese.subject == PT["%(account)s failed on %(repo)s"] % {"account": "RT", "repo": RT_REPO}
        assert english.subject == f"RT failed on {RT_REPO}"
        assert (portuguese.context["status_label"], english.context["status_label"]) == (PT["Failed"], "Failed")
        why = PT["No subscriber of {repos} can read it, so every admin got this. Add a subscriber on {account}'s page."]
        assert portuguese.context["why"] == why.format(repos=RT_REPO, account="RT")
        assert portuguese.body == f"Disk is full\n\n{portuguese.context['why']}"
        assert english.body == f"Disk is full\n\n{RT_WHY}"

    def test_a_fixed_summary_the_classifier_stored_in_english_reaches_a_portuguese_reader_translated(
        self, service_account, admins
    ):
        choose_language(admins[0], "pt")

        with catalog(PT, code="pt"):
            emit_run_notification(*_account_run(service_account, summary="Run failed."))

        assert Notification.objects.get(recipient=admins[0]).context["summary"] == PT["Run failed."]
        assert Notification.objects.get(recipient=admins[1]).context["summary"] == "Run failed."

    def test_the_render_runs_once_per_language(self, admins, member_user):
        choose_language(admins[0], "pt")
        choose_language(member_user, "pt")
        languages = []

        def render():
            languages.append(translation.get_language())
            return "s", "b", {}

        deliver_to_recipients(
            [*admins, member_user],
            source_type="sessions.Run",
            source_id="1",
            event_type=EventType.JOB_FINISHED,
            render=render,
            link_url="/",
            channels=[],
        )

        assert sorted(languages) == ["en", "pt"]
        assert dict(Notification.objects.values_list("recipient__username", "language")) == {
            "admin": "pt",
            "dora": "en",
            "member": "pt",
        }

    def test_a_schedules_run(self, member_user):
        choose_language(member_user, "pt")
        schedule = ScheduledJob.objects.create(
            user=member_user,
            name="Nightly",
            prompt="p",
            repos=[{"repo_id": RT_REPO, "ref": ""}],
            frequency=Frequency.DAILY,
            time="12:00",
        )

        with catalog(PT, code="pt"):
            emit_run_notification(*_finished(_in(member_user, origin=SessionOrigin.SCHEDULE, scheduled_job=schedule)))

        notification = Notification.objects.get()
        assert notification.language == "pt"
        assert notification.subject == PT["'%(name)s' failed on %(repo)s — %(owner)s"] % {
            "name": "Nightly",
            "repo": RT_REPO,
            "owner": str(member_user),
        }

    def test_a_batch(self, member_user):
        choose_language(member_user, "pt")
        batch_id = uuid.uuid4()
        runs = [
            _finished(_in(member_user), status=status, batch_id=batch_id)
            for status in (EnvelopeStatus.FAILED, EnvelopeStatus.ALL_CLEAR)
        ]

        with catalog(PT, code="pt"):
            for run, envelope in runs:
                emit_run_notification(run, envelope)

        rollup = Notification.objects.get(event_type=EventType.JOB_BATCH_FINISHED)
        assert rollup.language == "pt"
        assert rollup.subject == PT["Agent run batch: %(notable)d/%(total)d need a look — %(repos)s"] % {
            "notable": 1,
            "total": 2,
            "repos": RT_REPO,
        }

    @pytest.mark.parametrize("batched", [False, True], ids=["one-run", "batch"])
    def test_a_provider_failure_reaches_a_portuguese_reader_in_portuguese(self, member_user, batched):
        choose_language(member_user, "pt")
        entries = {**shipped("core"), **PT}
        failure = ("out_of_credits", "openrouter")
        batch = {"batch_id": uuid.uuid4()} if batched else {}
        runs = [
            _finished(
                _in(member_user),
                summary=stored_failure_message(*failure),
                failure_kind=failure[0],
                failure_provider=failure[1],
                **batch,
            )
        ]
        if batched:
            runs.append(_finished(_in(member_user), status=EnvelopeStatus.ALL_CLEAR, **batch))

        with catalog(entries, code="pt"):
            for run, envelope in runs:
                emit_run_notification(run, envelope)
            with translation.override("pt"):
                portuguese = stored_failure_message(*failure)

        context = Notification.objects.get().context
        said = context["notable_runs"][0]["ref"] if batched else context["summary"]
        assert said == portuguese

    def test_an_accounts_batch(self, service_account, admins):
        choose_language(admins[0], "pt")
        batch_id = uuid.uuid4()
        runs = [
            _finished(_in(service_account), status=status, batch_id=batch_id)
            for status in (EnvelopeStatus.FAILED, EnvelopeStatus.ALL_CLEAR)
        ]

        with catalog(PT, code="pt"):
            for run, envelope in runs:
                emit_run_notification(run, envelope)

        rollups = Notification.objects.filter(event_type=EventType.JOB_BATCH_FINISHED)
        assert rollups.get(recipient=admins[0]).subject == PT[
            "%(account)s's batch: %(notable)d/%(total)d need a look — %(repos)s"
        ] % {"account": "RT", "notable": 1, "total": 2, "repos": RT_REPO}
        assert rollups.get(recipient=admins[1]).subject == f"RT's batch: 1/2 need a look — {RT_REPO}"
