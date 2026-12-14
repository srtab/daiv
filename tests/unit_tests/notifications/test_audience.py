import logging
import uuid
from unittest.mock import patch

from django.db import transaction
from django.utils import timezone

import pytest
from notifications import audience
from notifications.audience import audience_ids, is_fallback, resolve_audience, session_audience, why_line
from notifications.choices import EnvelopeStatus
from notifications.models import Notification, RunAudience, RunEnvelope
from notifications.run_notifiers import emit_run_notification
from notifications.signals import store_run_audience
from sessions.models import Run, RunStatus, Session, SessionOrigin

from accounts.models import Role, User


def _person(username: str, *, role=Role.MEMBER, is_active=True) -> User:
    return User.objects.create_user(username=username, email=f"{username}@test.com", role=role, is_active=is_active)


@pytest.fixture
def people(db):
    """Ana and Dora are active admins, Eli an inactive admin and Bob a member."""
    return {
        "ana": _person("ana", role=Role.ADMIN),
        "dora": _person("dora", role=Role.ADMIN),
        "eli": _person("eli", role=Role.ADMIN, is_active=False),
        "bob": _person("bob"),
    }


@pytest.fixture(autouse=True)
def no_classification():
    with patch("notifications.signals.classify_run_task"):
        yield


def _run(user, *, status=RunStatus.RUNNING, repo_id="acme/infra", session=None, **fields) -> Run:
    session = session or Session.objects.create(
        thread_id=str(uuid.uuid4()), origin=SessionOrigin.API_JOB, repo_id=repo_id, user=user
    )
    return Run.objects.create(
        session=session, trigger_type=SessionOrigin.API_JOB, repo_id=repo_id, status=status, user=user, **fields
    )


def _members(run) -> set[str]:
    return set(RunAudience.objects.filter(run=run).values_list("user__username", flat=True))


@pytest.mark.django_db
class TestStoredAtTheRunsEnd:
    @pytest.mark.parametrize("status", [RunStatus.WAITING_INPUT, RunStatus.SUCCESSFUL, RunStatus.FAILED])
    def test_every_active_admin_is_stored_as_the_fallback(self, people, service_account, status, caplog):
        run = _run(service_account)

        with caplog.at_level(logging.WARNING, logger="daiv.notifications"):
            Run.objects.finish(run, status, finished_at=timezone.now())

        assert _members(run) == {"ana", "dora"}
        assert set(RunAudience.objects.filter(run=run).values_list("fallback", flat=True)) == {True}
        warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
        assert warnings == [f"Run {run.pk} on acme/infra has no eligible subscriber; every active admin hears it"]

    def test_a_muted_run_is_stored_too(self, people, service_account):
        run = _run(service_account, muted=True)

        Run.objects.finish(run, RunStatus.FAILED, finished_at=timezone.now())

        assert _members(run) == {"ana", "dora"}

    def test_a_persons_run_stores_none(self, people):
        run = _run(people["bob"])

        Run.objects.finish(run, RunStatus.WAITING_INPUT, finished_at=timezone.now())

        assert not RunAudience.objects.exists()

    def test_a_failure_inside_an_outer_transaction_rolls_back_only_its_savepoint(self, people, service_account):
        run = _run(service_account)

        def insert_each_twice(objs, **kwargs):
            # One row at a time: a single-batch bulk_create opens no atomic block, so Django wouldn't mark the outer
            # transaction for rollback on SQLite, where a failed INSERT leaves the transaction usable.
            for obj in [*objs, *objs]:
                RunAudience.objects.create(run_id=obj.run_id, user_id=obj.user_id, fallback=obj.fallback)

        with transaction.atomic():
            with patch.object(RunAudience.objects, "bulk_create", side_effect=insert_each_twice):
                Run.objects.finish(run, RunStatus.FAILED, finished_at=timezone.now())
            assert Run.objects.get(pk=run.pk).status == RunStatus.FAILED

        assert not RunAudience.objects.exists()


@pytest.mark.django_db
class TestResolveAudience:
    def test_stored_rows_are_returned_unchanged_after_the_admins_change(self, people, service_account):
        run = _run(service_account, status=RunStatus.WAITING_INPUT)
        resolve_audience(run)
        User.objects.filter(pk=people["ana"].pk).update(role=Role.MEMBER)
        _person("fay", role=Role.ADMIN)

        assert {u.username for u in resolve_audience(run)} == {"ana", "dora"}
        assert _members(run) == {"ana", "dora"}

    def test_a_caller_that_lost_the_race_returns_the_winners_rows(self, people, service_account, caplog):
        run = _run(service_account, status=RunStatus.WAITING_INPUT)
        RunAudience.objects.create(run=run, user=people["dora"], fallback=True)

        reads = iter([[], None])
        real_stored = audience._stored

        def stored_after_the_winner(r):
            # The first read happens before the winner committed; the second, under the lock, after.
            value = next(reads)
            return real_stored(r) if value is None else value

        with (
            patch.object(audience, "_stored", side_effect=stored_after_the_winner),
            caplog.at_level(logging.WARNING, logger="daiv.notifications"),
        ):
            members = resolve_audience(run)

        assert [u.username for u in members] == ["dora"]
        assert _members(run) == {"dora"}
        assert not caplog.records


@pytest.mark.django_db
class TestTheRunEndAndTheNotifier:
    """Both store the audience of a run they reach first; whichever goes second reads the first one's rows."""

    @pytest.fixture
    def waiting(self, people, service_account):
        run = _run(service_account, status=RunStatus.WAITING_INPUT, finished_at=timezone.now())
        envelope = RunEnvelope.objects.create(run=run, status=EnvelopeStatus.NEEDS_INPUT, summary="Which branch?")
        return Run.objects.select_related("user", "session").get(pk=run.pk), envelope

    @pytest.mark.parametrize("receiver_first", [True, False], ids=["receiver-first", "notifier-first"])
    def test_store_one_audience_and_one_notification_per_admin(self, waiting, receiver_first):
        run, envelope = waiting
        steps = [lambda: store_run_audience(sender=Run, run=run), lambda: emit_run_notification(run, envelope)]

        for step in steps if receiver_first else reversed(steps):
            step()

        assert _members(run) == {"ana", "dora"}
        assert sorted(Notification.objects.values_list("recipient__username", flat=True)) == ["ana", "dora"]

    def test_an_insert_that_loses_to_rows_already_stored_keeps_one_row_each(self, people, service_account):
        run = _run(service_account, status=RunStatus.WAITING_INPUT)
        RunAudience.objects.create(run=run, user=people["ana"], fallback=True)

        with patch.object(audience, "_stored", return_value=[]):
            members = resolve_audience(run)

        assert [u.username for u in members] == ["ana", "dora"]
        assert RunAudience.objects.filter(run=run).count() == 2


@pytest.mark.django_db
class TestReads:
    def test_audience_ids_are_the_stored_members(self, people, service_account):
        run = _run(service_account, status=RunStatus.FAILED)
        RunAudience.objects.create(run=run, user=people["dora"], fallback=True)

        assert audience_ids(run) == {people["dora"].pk}

    def test_audience_ids_without_rows_are_every_active_admin_and_store_nothing(self, people, service_account):
        run = _run(service_account, status=RunStatus.FAILED)

        assert audience_ids(run) == {people["ana"].pk, people["dora"].pk}
        assert not RunAudience.objects.exists()

    def test_a_run_with_fallback_members_or_none_is_the_fallback(self, people, service_account):
        run = _run(service_account, status=RunStatus.FAILED)
        assert is_fallback(run)

        RunAudience.objects.create(run=run, user=people["ana"], fallback=True)
        assert is_fallback(run)

        RunAudience.objects.create(run=run, user=people["dora"], fallback=False)
        assert not is_fallback(run)

    def test_a_sessions_audience_is_its_accounts_newest_ended_runs(self, people, service_account):
        first = _run(service_account, status=RunStatus.FAILED)
        RunAudience.objects.create(run=first, user=people["ana"], fallback=True)
        newest = _run(service_account, status=RunStatus.WAITING_INPUT, session=first.session)
        RunAudience.objects.create(run=newest, user=people["dora"], fallback=True)
        _run(service_account, status=RunStatus.RUNNING, session=first.session)
        _run(people["ana"], status=RunStatus.SUCCESSFUL, session=first.session)

        audience = session_audience(first.session)

        assert [u.username for u in audience.members] == ["dora"]
        assert audience.fallback

    def test_a_session_with_no_ended_run_of_its_account_reaches_every_active_admin(self, people, service_account):
        run = _run(service_account, status=RunStatus.RUNNING)

        audience = session_audience(run.session)

        assert [u.username for u in audience.members] == ["ana", "dora"]
        assert audience.fallback
        assert not RunAudience.objects.exists()

    def test_the_why_line_names_the_account_and_the_repositories(self, service_account):
        assert (
            why_line(service_account, "acme/infra")
            == "RT's runs on acme/infra reach every admin, so you got this as an admin."
        )
