import uuid
from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock, patch

from django.db import DatabaseError, connection
from django.utils import timezone

import pytest
from django_tasks_db.models import DBTaskResult, get_date_max
from notifications.choices import EventType
from notifications.models import Notification
from notifications.signals import on_schedule_dispatch_failed
from sessions.models import Run, SessionOrigin

from accounts.models import User
from codebase.authorization import RepositoryAccessDenied
from schedules.models import DispatchError, Frequency, ScheduledJob
from schedules.signals import schedule_dispatch_failed
from schedules.tasks import dispatch_scheduled_jobs_cron_task


def _make_task_result() -> MagicMock:
    """Build a real DBTaskResult row so ``create_activity`` can link to it via FK."""
    task_id = uuid.uuid4()
    DBTaskResult.objects.create(
        id=task_id,
        status="READY",
        task_path="sessions.executor.tasks.run_job_task",
        args_kwargs={"args": [], "kwargs": {}},
        queue_name="default",
        backend_name="default",
        run_after=get_date_max(),
        return_value={},
    )
    return MagicMock(id=task_id)


async def _amake_task_result() -> MagicMock:
    task_id = uuid.uuid4()
    await DBTaskResult.objects.acreate(
        id=task_id,
        status="READY",
        task_path="sessions.executor.tasks.run_job_task",
        args_kwargs={"args": [], "kwargs": {}},
        queue_name="default",
        backend_name="default",
        run_after=get_date_max(),
        return_value={},
    )
    return MagicMock(id=task_id)


@pytest.mark.django_db(transaction=True)
def test_dispatch_single_repo_propagates_agent_override(member_user):
    past = datetime.now(tz=UTC) - timedelta(minutes=1)
    schedule = ScheduledJob.objects.create(
        user=member_user,
        name="daily",
        prompt="do stuff",
        repos=[{"repo_id": "acme/repo", "ref": ""}],
        frequency="daily",
        time="09:00",
        agent_model="openrouter:anthropic/claude-opus-4.6",
        agent_thinking_level="high",
        is_enabled=True,
        next_run_at=past,
    )

    with patch("sessions.queue.run_job_task") as mock_task:

        async def _aenqueue(**kwargs):
            return await _amake_task_result()

        mock_task.aenqueue.side_effect = _aenqueue
        dispatch_scheduled_jobs_cron_task.func()

    run = Run.objects.get(session__scheduled_job=schedule)
    assert run.trigger_type == SessionOrigin.SCHEDULE
    assert run.agent_model == "openrouter:anthropic/claude-opus-4.6"
    assert run.agent_thinking_level == "high"
    assert run.batch_id is not None


@pytest.mark.django_db(transaction=True)
def test_dispatch_single_repo_auto_override(member_user):
    past = datetime.now(tz=UTC) - timedelta(minutes=1)
    schedule = ScheduledJob.objects.create(
        user=member_user,
        name="daily",
        prompt="do stuff",
        repos=[{"repo_id": "acme/repo", "ref": ""}],
        frequency="daily",
        time="09:00",
        is_enabled=True,
        next_run_at=past,
    )

    with patch("sessions.queue.run_job_task") as mock_task:

        async def _aenqueue(**kwargs):
            return await _amake_task_result()

        mock_task.aenqueue.side_effect = _aenqueue
        dispatch_scheduled_jobs_cron_task.func()

    run = Run.objects.get(session__scheduled_job=schedule)
    assert run.agent_model == ""
    assert run.agent_thinking_level == ""


@pytest.mark.django_db(transaction=True)
def test_dispatch_three_repos_creates_three_activities_sharing_batch(member_user):
    past = datetime.now(tz=UTC) - timedelta(minutes=1)
    schedule = ScheduledJob.objects.create(
        user=member_user,
        name="daily",
        prompt="do stuff",
        repos=[{"repo_id": "o/a", "ref": ""}, {"repo_id": "o/b", "ref": "dev"}, {"repo_id": "o/c", "ref": ""}],
        frequency="daily",
        time="09:00",
        is_enabled=True,
        next_run_at=past,
    )

    with patch("sessions.queue.run_job_task") as mock_task:

        async def _aenqueue(**kwargs):
            return await _amake_task_result()

        mock_task.aenqueue.side_effect = _aenqueue
        dispatch_scheduled_jobs_cron_task.func()

    runs = list(Run.objects.filter(session__scheduled_job=schedule))
    assert len(runs) == 3
    batches = {r.batch_id for r in runs}
    assert len(batches) == 1
    schedule.refresh_from_db()
    assert schedule.last_run_batch_id == next(iter(batches))


@pytest.mark.django_db(transaction=True)
def test_dispatch_runs_every_saved_repository_over_a_lowered_limit(member_user, monkeypatch):
    schedule = ScheduledJob.objects.create(
        user=member_user,
        name="daily",
        prompt="do stuff",
        repos=[{"repo_id": f"o/r{i}", "ref": ""} for i in range(5)],
        frequency="daily",
        time="09:00",
        is_enabled=True,
        next_run_at=datetime.now(tz=UTC) - timedelta(minutes=1),
    )
    monkeypatch.setenv("DAIV_JOBS_MAX_HANDOFF_REPOSITORIES", "3")

    with patch("sessions.queue.run_job_task") as mock_task:

        async def _aenqueue(**kwargs):
            return await _amake_task_result()

        mock_task.aenqueue.side_effect = _aenqueue
        dispatch_scheduled_jobs_cron_task.func()

    assert Run.objects.filter(session__scheduled_job=schedule).count() == 5
    schedule.refresh_from_db()
    assert schedule.failing_since is None
    assert schedule.next_run_at > datetime.now(tz=UTC)


@pytest.mark.django_db(transaction=True)
def test_dispatch_advances_next_run_on_success(member_user):
    past = datetime.now(tz=UTC) - timedelta(minutes=1)
    schedule = ScheduledJob.objects.create(
        user=member_user,
        name="daily",
        prompt="x",
        repos=[{"repo_id": "x/y", "ref": ""}],
        frequency="daily",
        time="09:00",
        is_enabled=True,
        next_run_at=past,
    )

    with patch("sessions.queue.run_job_task") as mock_task:

        async def _aenqueue(**kwargs):
            return await _amake_task_result()

        mock_task.aenqueue.side_effect = _aenqueue
        dispatch_scheduled_jobs_cron_task.func()

    schedule.refresh_from_db()
    assert schedule.next_run_at is not None
    assert schedule.next_run_at > past


@pytest.mark.django_db(transaction=True)
def test_dispatch_once_schedule_auto_disables_on_success(member_user):
    past = datetime.now(tz=UTC) - timedelta(minutes=1)
    schedule = ScheduledJob.objects.create(
        user=member_user,
        name="one-off",
        prompt="do stuff",
        repos=[{"repo_id": "acme/repo", "ref": ""}],
        frequency=Frequency.ONCE,
        run_at=past,
        is_enabled=True,
        next_run_at=past,
    )

    with patch("sessions.queue.run_job_task") as mock_task:

        async def _aenqueue(**kwargs):
            return await _amake_task_result()

        mock_task.aenqueue.side_effect = _aenqueue
        dispatch_scheduled_jobs_cron_task.func()

    schedule.refresh_from_db()
    assert schedule.is_enabled is False
    assert schedule.next_run_at is None
    assert schedule.run_count == 1
    assert schedule.run_at == past  # preserved for audit


@pytest.mark.django_db(transaction=True)
def test_dispatch_once_schedule_auto_disables_on_failure(member_user):
    past = datetime.now(tz=UTC) - timedelta(minutes=1)
    schedule = ScheduledJob.objects.create(
        user=member_user,
        name="one-off",
        prompt="do stuff",
        repos=[{"repo_id": "acme/repo", "ref": ""}],
        frequency=Frequency.ONCE,
        run_at=past,
        is_enabled=True,
        next_run_at=past,
    )

    with patch("sessions.services.submit_batch_runs", side_effect=RuntimeError("boom")):
        dispatch_scheduled_jobs_cron_task.func()

    schedule.refresh_from_db()
    assert schedule.is_enabled is False
    assert schedule.next_run_at is None


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("owner_active,expected_runs", [(True, 1), (False, 0)])
def test_dispatch_respects_owner_is_active(member_user, owner_active, expected_runs):
    member_user.is_active = owner_active
    member_user.save(update_fields=["is_active"])
    past = datetime.now(tz=UTC) - timedelta(minutes=1)
    schedule = ScheduledJob.objects.create(
        user=member_user,
        name="daily",
        prompt="do stuff",
        repos=[{"repo_id": "acme/repo", "ref": ""}],
        frequency="daily",
        time="09:00",
        is_enabled=True,
        next_run_at=past,
    )

    with patch("sessions.queue.run_job_task") as mock_task:

        async def _aenqueue(**kwargs):
            return await _amake_task_result()

        mock_task.aenqueue.side_effect = _aenqueue
        dispatch_scheduled_jobs_cron_task.func()

    schedule.refresh_from_db()
    assert Run.objects.filter(session__scheduled_job=schedule).count() == expected_runs
    if owner_active:
        assert schedule.next_run_at > past  # advanced to next cron tick
    else:
        # Not advanced — the schedule can resume from here on reactivation.
        assert schedule.next_run_at == past


@pytest.mark.django_db(transaction=True)
def test_dispatch_resumes_after_owner_reactivated(member_user):
    member_user.is_active = False
    member_user.save(update_fields=["is_active"])
    past = datetime.now(tz=UTC) - timedelta(minutes=1)
    schedule = ScheduledJob.objects.create(
        user=member_user,
        name="daily",
        prompt="do stuff",
        repos=[{"repo_id": "acme/repo", "ref": ""}],
        frequency="daily",
        time="09:00",
        is_enabled=True,
        next_run_at=past,
    )

    with patch("sessions.queue.run_job_task") as mock_task:

        async def _aenqueue(**kwargs):
            return await _amake_task_result()

        mock_task.aenqueue.side_effect = _aenqueue

        # Inactive owner: skipped, no run, next_run_at untouched.
        dispatch_scheduled_jobs_cron_task.func()
        assert Run.objects.filter(session__scheduled_job=schedule).count() == 0
        schedule.refresh_from_db()
        assert schedule.next_run_at == past

        # Reactivate: fires once and advances to the next cron tick.
        member_user.is_active = True
        member_user.save(update_fields=["is_active"])
        dispatch_scheduled_jobs_cron_task.func()

    assert Run.objects.filter(session__scheduled_job=schedule).count() == 1
    schedule.refresh_from_db()
    assert schedule.next_run_at > datetime.now(tz=UTC)


@pytest.mark.django_db(transaction=True)
def test_dispatch_skips_only_inactive_owner_in_mixed_run(member_user):
    inactive_owner = User.objects.create_user(
        username="inactive_owner",
        email="inactive_owner@test.com",
        password="testpass123",  # noqa: S106
        is_active=False,
    )
    past = datetime.now(tz=UTC) - timedelta(minutes=1)
    active_schedule = ScheduledJob.objects.create(
        user=member_user,
        name="active",
        prompt="do stuff",
        repos=[{"repo_id": "acme/repo", "ref": ""}],
        frequency="daily",
        time="09:00",
        is_enabled=True,
        next_run_at=past,
    )
    inactive_schedule = ScheduledJob.objects.create(
        user=inactive_owner,
        name="inactive",
        prompt="do stuff",
        repos=[{"repo_id": "acme/repo", "ref": ""}],
        frequency="daily",
        time="09:00",
        is_enabled=True,
        next_run_at=past,
    )

    with patch("sessions.queue.run_job_task") as mock_task:

        async def _aenqueue(**kwargs):
            return await _amake_task_result()

        mock_task.aenqueue.side_effect = _aenqueue
        dispatch_scheduled_jobs_cron_task.func()

    # Selectivity: only the active owner's schedule dispatched; the inactive
    # owner's was skipped even though both were due in the same run.
    assert Run.objects.filter(session__scheduled_job__in=[active_schedule, inactive_schedule]).count() == 1
    assert Run.objects.filter(session__scheduled_job=active_schedule).count() == 1
    assert Run.objects.filter(session__scheduled_job=inactive_schedule).count() == 0
    active_schedule.refresh_from_db()
    inactive_schedule.refresh_from_db()
    assert active_schedule.next_run_at > past  # advanced
    assert inactive_schedule.next_run_at == past  # untouched


@pytest.mark.django_db(transaction=True)
def test_dispatch_stamps_the_schedules_switches_onto_session(member_user):
    past = datetime.now(tz=UTC) - timedelta(minutes=1)
    schedule = ScheduledJob.objects.create(
        user=member_user,
        name="daily",
        prompt="do stuff",
        repos=[{"repo_id": "acme/repo", "ref": ""}],
        frequency="daily",
        time="09:00",
        mcp_overrides={"a": "off"},
        plugin_overrides={"devkit": "on"},
        is_enabled=True,
        next_run_at=past,
    )

    with patch("sessions.queue.run_job_task") as mock_task:

        async def _aenqueue(**kwargs):
            return await _amake_task_result()

        mock_task.aenqueue.side_effect = _aenqueue
        dispatch_scheduled_jobs_cron_task.func()

    from sessions.models import Session

    session = Session.objects.get(scheduled_job=schedule)
    assert (session.mcp_overrides, session.plugin_overrides) == ({"a": "off"}, {"devkit": "on"})
    assert mock_task.aenqueue.call_args.kwargs["plugin_switches"] is True


@pytest.mark.django_db(transaction=True)
def test_dispatch_skips_once_schedule_of_inactive_owner_without_retiring(member_user):
    member_user.is_active = False
    member_user.save(update_fields=["is_active"])
    past = datetime.now(tz=UTC) - timedelta(minutes=1)
    schedule = ScheduledJob.objects.create(
        user=member_user,
        name="one-off",
        prompt="do stuff",
        repos=[{"repo_id": "acme/repo", "ref": ""}],
        frequency=Frequency.ONCE,
        run_at=past,
        is_enabled=True,
        next_run_at=past,
    )

    with patch("sessions.queue.run_job_task") as mock_task:

        async def _aenqueue(**kwargs):
            return await _amake_task_result()

        mock_task.aenqueue.side_effect = _aenqueue
        dispatch_scheduled_jobs_cron_task.func()

    schedule.refresh_from_db()
    # Skipped, not retired: a ONCE schedule owned by an inactive user must keep
    # is_enabled=True and its next_run_at intact so it fires exactly once when
    # the owner is reactivated — not be consumed by the ONCE auto-disable path.
    assert Run.objects.filter(session__scheduled_job=schedule).count() == 0
    assert schedule.is_enabled is True
    assert schedule.next_run_at == past
    assert schedule.run_count == 0


async def _aenqueue_ok(**kwargs):
    return await _amake_task_result()


def _due_daily(user, **fields):
    return ScheduledJob.objects.create(
        user=user,
        name=fields.pop("name", "daily"),
        prompt="do stuff",
        repos=fields.pop("repos", [{"repo_id": "acme/repo", "ref": ""}]),
        frequency="daily",
        time="09:00",
        is_enabled=True,
        next_run_at=datetime.now(tz=UTC) - timedelta(minutes=1),
        **fields,
    )


def _make_due(schedule):
    ScheduledJob.objects.filter(pk=schedule.pk).update(next_run_at=datetime.now(tz=UTC) - timedelta(minutes=1))


def _dispatch(*, denied=None, aenqueue=_aenqueue_ok):
    with (
        patch("sessions.admission.assert_can_run", side_effect=denied, return_value=None),
        patch("sessions.queue.run_job_task") as mock_task,
    ):
        mock_task.aenqueue.side_effect = aenqueue
        dispatch_scheduled_jobs_cron_task.func()


NOTIFY_UID = "notifications.on_schedule_dispatch_failed"


def _failure_notices():
    return Notification.objects.filter(event_type=EventType.SCHEDULE_DISPATCH_FAILED)


@pytest.mark.django_db(transaction=True)
def test_dispatch_unexpected_error_records_the_failure_and_notifies(member_user):
    schedule = _due_daily(member_user)

    with patch("sessions.services.submit_batch_runs", side_effect=RuntimeError("boom")):
        dispatch_scheduled_jobs_cron_task.func()

    schedule.refresh_from_db()
    assert schedule.dispatch_error == DispatchError.UNEXPECTED
    assert schedule.dispatch_error_repo_ids == []
    assert schedule.failing_since is not None
    assert list(_failure_notices().values_list("recipient", flat=True)) == [member_user.pk]


@pytest.mark.django_db(transaction=True)
def test_dispatch_denied_records_the_failure_without_counting_a_run(member_user):
    schedule = _due_daily(member_user)
    before = datetime.now(tz=UTC)

    _dispatch(denied=RepositoryAccessDenied(["acme/repo"]))

    schedule.refresh_from_db()
    assert schedule.failing_since >= before
    assert schedule.dispatch_error == DispatchError.REPO_ACCESS_DENIED
    assert schedule.dispatch_error_repo_ids == ["acme/repo"]
    assert (schedule.last_run_at, schedule.run_count) == (None, 0)


@pytest.mark.django_db(transaction=True)
def test_a_failed_dispatch_sends_schedule_dispatch_failed_after_commit(member_user):
    schedule = _due_daily(member_user)
    received = []

    def receiver(sender, signal, **kwargs):
        received.append({"sender": sender, "in_atomic_block": connection.in_atomic_block, **kwargs})

    schedule_dispatch_failed.connect(receiver, weak=False, dispatch_uid="test-dispatch-failed")
    try:
        _dispatch(denied=RepositoryAccessDenied(["acme/repo"]))
    finally:
        schedule_dispatch_failed.disconnect(dispatch_uid="test-dispatch-failed")

    assert received == [{"sender": ScheduledJob, "in_atomic_block": False, "schedule_pk": schedule.pk}]


@pytest.mark.django_db(transaction=True)
def test_a_receiver_that_raises_first_does_not_stop_the_owner_notice(member_user):
    _due_daily(member_user)

    def boom(sender, **kwargs):
        raise RuntimeError("receiver down")

    schedule_dispatch_failed.disconnect(dispatch_uid=NOTIFY_UID)
    schedule_dispatch_failed.connect(boom, weak=False, dispatch_uid="test-dispatch-failed-boom")
    schedule_dispatch_failed.connect(on_schedule_dispatch_failed, dispatch_uid=NOTIFY_UID)
    try:
        _dispatch(denied=RepositoryAccessDenied(["acme/repo"]))
    finally:
        schedule_dispatch_failed.disconnect(dispatch_uid="test-dispatch-failed-boom")

    assert list(_failure_notices().values_list("recipient", flat=True)) == [member_user.pk]


@pytest.mark.django_db(transaction=True)
def test_a_repeat_denial_keeps_the_streak_and_notifies_once(member_user):
    schedule = _due_daily(member_user)
    _dispatch(denied=RepositoryAccessDenied(["acme/repo"]))
    schedule.refresh_from_db()
    streak_start = schedule.failing_since

    _make_due(schedule)
    _dispatch(denied=RepositoryAccessDenied(["acme/other"]))

    schedule.refresh_from_db()
    assert schedule.dispatch_error_repo_ids == ["acme/other"]
    assert schedule.failing_since == streak_start
    assert list(_failure_notices().values_list("recipient", flat=True)) == [member_user.pk]


@pytest.mark.django_db(transaction=True)
def test_successful_dispatch_ends_the_failing_streak(member_user):
    schedule = _due_daily(
        member_user,
        failing_since=datetime.now(tz=UTC) - timedelta(days=3),
        dispatch_error=DispatchError.REPO_ACCESS_DENIED,
        dispatch_error_repo_ids=["acme/repo"],
    )

    _dispatch()

    schedule.refresh_from_db()
    assert schedule.run_count == 1
    assert (schedule.failing_since, schedule.dispatch_error, schedule.dispatch_error_repo_ids) == (None, "", [])


@pytest.mark.django_db(transaction=True)
def test_a_batch_whose_every_repo_fails_to_enqueue_is_a_failed_dispatch(member_user):
    schedule = _due_daily(member_user)

    async def _broker_down(**kwargs):
        raise RuntimeError("broker down")

    _dispatch(aenqueue=_broker_down)

    schedule.refresh_from_db()
    assert schedule.dispatch_error == DispatchError.UNEXPECTED
    assert schedule.failing_since is not None
    assert (schedule.run_count, schedule.last_run_at, schedule.last_run_batch_id) == (0, None, None)
    assert schedule.next_run_at > datetime.now(tz=UTC)
    assert _failure_notices().count() == 1


@pytest.mark.django_db(transaction=True)
def test_a_batch_where_some_repos_start_still_ends_the_failing_streak(member_user):
    schedule = _due_daily(
        member_user,
        repos=[{"repo_id": "acme/ok", "ref": ""}, {"repo_id": "acme/broken", "ref": ""}],
        failing_since=datetime.now(tz=UTC) - timedelta(days=1),
        dispatch_error=DispatchError.UNEXPECTED,
    )

    async def _aenqueue(**kwargs):
        if kwargs["repo_id"] == "acme/broken":
            raise RuntimeError("broker hiccup")
        return await _amake_task_result()

    _dispatch(aenqueue=_aenqueue)

    schedule.refresh_from_db()
    assert schedule.run_count == 1
    assert schedule.failing_since is None


@pytest.mark.django_db(transaction=True)
def test_a_schedule_that_cannot_advance_is_disabled_with_its_failure_on_record(member_user):
    schedule = _due_daily(member_user)

    with patch.object(ScheduledJob, "advance_after_dispatch", side_effect=ValueError("bad cron")):
        _dispatch(denied=RepositoryAccessDenied(["acme/repo"]))

    schedule.refresh_from_db()
    assert (schedule.is_enabled, schedule.next_run_at) == (False, None)
    assert schedule.dispatch_error == DispatchError.REPO_ACCESS_DENIED
    assert schedule.dispatch_error_repo_ids == ["acme/repo"]
    assert schedule.failing_since is not None
    assert _failure_notices().count() == 1


@pytest.mark.django_db(transaction=True)
def test_disabling_keeps_the_streak_start_of_an_already_failing_schedule(member_user):
    streak_start = datetime.now(tz=UTC) - timedelta(days=2)
    schedule = _due_daily(member_user, failing_since=streak_start, dispatch_error=DispatchError.UNEXPECTED)

    with patch.object(ScheduledJob, "advance_after_dispatch", side_effect=ValueError("bad cron")):
        _dispatch(denied=RepositoryAccessDenied(["acme/repo"]))

    schedule.refresh_from_db()
    assert schedule.is_enabled is False
    assert schedule.failing_since == streak_start


@pytest.mark.django_db(transaction=True)
def test_a_database_error_recording_one_failure_keeps_the_other_dispatches(member_user):
    denied = _due_daily(member_user, name="denied", repos=[{"repo_id": "acme/denied", "ref": ""}])
    healthy = _due_daily(member_user, name="healthy", repos=[{"repo_id": "acme/ok", "ref": ""}])

    def can_run(user, repo_ids):
        if "acme/denied" in repo_ids:
            raise RepositoryAccessDenied(["acme/denied"])

    original = ScheduledJob._do_update

    def _do_update(self, base_qs, using, pk_val, values, update_fields, *args, **kwargs):
        if self.pk == denied.pk:
            raise DatabaseError("statement timeout")
        return original(self, base_qs, using, pk_val, values, update_fields, *args, **kwargs)

    with patch.object(ScheduledJob, "_do_update", _do_update):
        _dispatch(denied=can_run)

    healthy.refresh_from_db()
    denied.refresh_from_db()
    assert healthy.run_count == 1
    assert denied.is_enabled is False
    assert denied.dispatch_error == DispatchError.REPO_ACCESS_DENIED


@pytest.mark.django_db(transaction=True)
def test_each_failing_owner_gets_their_own_notice(member_user, admin_user):
    _due_daily(member_user, name="a")
    _due_daily(admin_user, name="b")

    _dispatch(denied=RepositoryAccessDenied(["acme/repo"]))

    assert sorted(_failure_notices().values_list("recipient", flat=True)) == sorted([member_user.pk, admin_user.pk])


@pytest.mark.django_db(transaction=True)
def test_a_notice_lost_to_an_error_is_sent_on_the_next_failure(member_user):
    schedule = _due_daily(member_user)

    with patch("notifications.schedule_notifiers._render_payload", side_effect=RuntimeError("render failed")):
        _dispatch(denied=RepositoryAccessDenied(["acme/repo"]))
    assert not _failure_notices().exists()

    _make_due(schedule)
    _dispatch(denied=RepositoryAccessDenied(["acme/repo"]))

    assert _failure_notices().count() == 1


@pytest.mark.django_db(transaction=True)
def test_a_schedule_that_recovers_and_fails_again_notifies_twice(member_user):
    schedule = _due_daily(member_user)

    _dispatch(denied=RepositoryAccessDenied(["acme/repo"]))
    _make_due(schedule)
    _dispatch()
    schedule.refresh_from_db()
    assert schedule.failing_since is None
    _make_due(schedule)
    _dispatch(denied=RepositoryAccessDenied(["acme/repo"]))

    assert _failure_notices().count() == 2


SONNET = "openrouter:anthropic/claude-sonnet-5.5"
HAIKU = "openrouter:anthropic/claude-haiku-4.5"


@pytest.mark.django_db(transaction=True)
@pytest.mark.usefixtures("model_providers")
@pytest.mark.parametrize(
    ("own", "expected"),
    [
        pytest.param({}, (SONNET, "high"), id="names-nothing"),
        pytest.param({"agent_model": HAIKU}, (HAIKU, "high"), id="names-a-model"),
    ],
)
def test_a_service_accounts_schedule_runs_on_its_defaults_where_it_names_none(service_account, own, expected):
    User.objects.filter(pk=service_account.pk).update(default_agent_model=SONNET, default_agent_thinking_level="high")
    schedule = _due_daily(service_account, **own)

    _dispatch()

    run = Run.objects.select_related("session").get(session__scheduled_job=schedule)
    assert (run.agent_model, run.agent_thinking_level) == expected
    assert (run.session.agent_model, run.session.agent_thinking_level) == expected


@pytest.mark.django_db(transaction=True)
@pytest.mark.usefixtures("model_providers")
@pytest.mark.parametrize(("own", "ends"), [({}, True), ({"agent_model": HAIKU}, False)], ids=["default", "own-model"])
def test_a_schedule_that_starts_on_the_default_model_ends_the_accounts_cant_run_state(service_account, own, ends):
    User.objects.filter(pk=service_account.pk).update(
        default_agent_model=SONNET, default_model_failing_since=timezone.now()
    )
    schedule = _due_daily(service_account, **own)

    _dispatch()

    assert Run.objects.filter(session__scheduled_job=schedule).exists()
    assert (User.objects.get(pk=service_account.pk).default_model_failing_since is None) is ends


@pytest.mark.django_db(transaction=True)
@pytest.mark.usefixtures("model_providers")
@pytest.mark.parametrize(
    "outcome",
    [{"denied": RepositoryAccessDenied(["acme/repo"])}, {"aenqueue": RuntimeError("no queue")}],
    ids=["denied", "every-enqueue-failed"],
)
def test_a_dispatch_that_starts_nothing_keeps_the_accounts_cant_run_state(service_account, outcome):
    User.objects.filter(pk=service_account.pk).update(
        default_agent_model=SONNET, default_model_failing_since=timezone.now()
    )
    _due_daily(service_account)

    _dispatch(**outcome)

    assert User.objects.get(pk=service_account.pk).default_model_failing_since is not None


@pytest.mark.django_db(transaction=True)
@pytest.mark.usefixtures("model_providers")
def test_an_unusable_default_model_fails_the_schedule_alone(service_account, admin_user):
    User.objects.filter(pk=service_account.pk).update(default_agent_model="off:model-x")
    schedule = _due_daily(service_account)

    _dispatch()

    schedule.refresh_from_db()
    assert (schedule.dispatch_error, schedule.dispatch_error_model) == (
        DispatchError.DEFAULT_MODEL_UNUSABLE,
        "off:model-x",
    )
    assert schedule.dispatch_error_message == "RT's default model, off:model-x, is no longer available"
    assert not Run.objects.exists()
    assert User.objects.get(pk=service_account.pk).default_model_failing_since is None
    notice = _failure_notices().get()
    assert notice.recipient_id == admin_user.pk
    assert "RT's default model, off:model-x, is no longer available. Pick another on RT's page" in notice.body
    assert not Notification.objects.filter(event_type=EventType.SERVICE_ACCOUNT_MODEL_REFUSED).exists()


def _dispatch_at(monkeypatch, now: datetime) -> list[ScheduledJob]:
    """Run one dispatcher pass at ``now``, returning the schedules it started."""

    class _At(datetime):
        @classmethod
        def now(cls, tz=None):
            return now

    started = []

    def _submit(**kwargs):
        started.append(kwargs["scheduled_job"])
        return MagicMock(runs=[MagicMock()], batch_id=uuid.uuid4())

    monkeypatch.setattr("schedules.tasks.datetime", _At)
    with patch("sessions.services.submit_batch_runs", side_effect=_submit):
        dispatch_scheduled_jobs_cron_task.func()
    return started


@pytest.mark.django_db
def test_a_pass_moves_the_schedules_to_a_new_time_zone_before_it_picks_the_due_ones(member_user, monkeypatch):
    monkeypatch.setenv("DAIV_TIME_ZONE", "Europe/Berlin")
    run_at = datetime(2027, 1, 10, 10, tzinfo=UTC)
    once = ScheduledJob.objects.create(
        user=member_user,
        name="once",
        prompt="do stuff",
        repos=[{"repo_id": "acme/repo", "ref": ""}],
        frequency=Frequency.ONCE,
        run_at=run_at,
        next_run_at=run_at,
        time_zone="Europe/Lisbon",
    )
    daily = _due_daily(member_user, time_zone="Europe/Lisbon")
    ScheduledJob.objects.filter(pk=daily.pk).update(next_run_at=datetime(2027, 1, 11, 9, tzinfo=UTC))

    passes = [
        _dispatch_at(monkeypatch, moment)
        for moment in (
            datetime(2027, 1, 10, 9, 0, 30, tzinfo=UTC),
            datetime(2027, 1, 11, 8, 0, 30, tzinfo=UTC),
            datetime(2027, 1, 11, 9, 0, 30, tzinfo=UTC),
        )
    ]

    assert passes == [[once], [daily], []]
    daily.refresh_from_db()
    assert daily.next_run_at == datetime(2027, 1, 12, 8, tzinfo=UTC)


@pytest.mark.django_db
def test_a_pass_whose_schedules_cannot_follow_the_time_zone_still_dispatches_the_due_ones(
    member_user, monkeypatch, caplog
):
    def _fails(now):
        raise RuntimeError("boom")

    monkeypatch.setattr(ScheduledJob.objects, "follow_time_zone", _fails)
    daily = _due_daily(member_user)

    assert _dispatch_at(monkeypatch, datetime.now(tz=UTC)) == [daily]
    assert "Could not move the schedules to the instance's time zone" in caplog.text
