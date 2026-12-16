import logging
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

from django.db import connection, transaction
from django.db.models.sql.compiler import SQLCompiler
from django.utils import timezone

import pytest
from allauth.socialaccount.models import SocialAccount
from notifications import audience
from notifications.audience import (
    audience_ids,
    fallback_line,
    is_fallback,
    reader_why,
    resolve_audience,
    session_audience,
    subscriber_line,
)
from notifications.choices import EnvelopeStatus
from notifications.models import Notification, RunAudience, RunEnvelope
from notifications.run_notifiers import emit_run_notification
from notifications.signals import store_run_audience
from sessions.models import Run, RunStatus, Session, SessionOrigin, SessionRepository, SessionSubmodule

from accounts.models import Role, User
from codebase.authorization import viewable_repo_ids
from codebase.base import GitPlatform
from codebase.conf import settings as codebase_settings
from codebase.models import RepositoryAccess, RepositoryCatalog, ServiceAccountRepository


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

    def test_a_rival_that_stores_before_the_lock_is_granted_wins(self, people, service_account):
        run = _run(service_account, status=RunStatus.WAITING_INPUT)
        compile_sql = SQLCompiler.as_sql

        def lock_granted_after_the_rival(compiler, *args, **kwargs):
            if compiler.query.select_for_update:
                RunAudience.objects.get_or_create(run=run, user=people["bob"])
            return compile_sql(compiler, *args, **kwargs)

        with patch.object(SQLCompiler, "as_sql", lock_granted_after_the_rival):
            members = resolve_audience(run)

        assert [u.username for u in members] == ["bob"]
        assert _members(run) == {"bob"}


@pytest.mark.skipif(connection.vendor != "postgresql", reason="SQLite takes no row lock")
@pytest.mark.django_db(transaction=True)
def test_two_callers_at_once_store_one_audience(people, service_account):
    run = _run(service_account, status=RunStatus.WAITING_INPUT)
    both_found_none = threading.Barrier(2, timeout=10)
    real_stored, read_before = audience._stored, threading.local()

    def stored(r):
        members = real_stored(r)
        if not getattr(read_before, "lock", False):
            read_before.lock = True
            both_found_none.wait()
        return members

    def resolve():
        try:
            return [member.username for member in resolve_audience(run)]
        finally:
            connection.close()

    with (
        patch.object(audience, "_stored", side_effect=stored),
        patch.object(audience, "eligible_subscribers", side_effect=[[people["bob"]], [people["dora"]]]),
        ThreadPoolExecutor(2) as pool,
    ):
        first, second = (future.result() for future in [pool.submit(resolve) for _ in range(2)])

    assert first == second
    assert _members(run) == set(first)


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


def _grant(person: User, repo_id: str, level: str) -> None:
    provider = codebase_settings.CLIENT.value
    SocialAccount.objects.get_or_create(user=person, provider=provider, uid=f"uid-{person.username}")
    RepositoryAccess.objects.create(
        provider=provider,
        uid=f"uid-{person.username}",
        username=person.username,
        repo_id=repo_id,
        access_level=level,
        synced_at=timezone.now(),
    )


def _subscribe(account: User, repo_id: str, *people: User) -> ServiceAccountRepository:
    row, _ = ServiceAccountRepository.objects.get_or_create(
        service_account=account, provider=codebase_settings.CLIENT.value, repo_id=repo_id
    )
    row.subscribers.add(*people)
    return row


@pytest.mark.django_db
class TestEligibleSubscribers:
    """Carla writes web-shop, shared and vendor; Bruno reads web-shop and shared but not vendor; Fay subscribes only
    to shared."""

    @pytest.fixture
    def subscribers(self, people, platform):
        carla, bruno, fay = _person("carla"), _person("bruno"), _person("fay")
        for repo_id in ("acme/web-shop", "acme/shared", "acme/vendor"):
            _grant(carla, repo_id, "write")
            _grant(fay, repo_id, "write")
        for repo_id in ("acme/web-shop", "acme/shared"):
            _grant(bruno, repo_id, "read")
        return {"carla": carla, "bruno": bruno, "fay": fay}

    @pytest.fixture
    def session(self, service_account, subscribers):
        session = Session.objects.create(
            thread_id=str(uuid.uuid4()), origin=SessionOrigin.API_JOB, repo_id="acme/web-shop", user=service_account
        )
        SessionRepository.objects.create(session=session, position=1, repo_id="acme/shared")
        SessionSubmodule.objects.create(
            session=session,
            root_repo_id="acme/web-shop",
            parent_repo_id="acme/web-shop",
            path="vendor",
            repo_id="acme/vendor",
        )
        return session

    def test_the_main_repositorys_subscribers_who_read_everything_hear_it_and_nobody_else(
        self, people, service_account, subscribers, session, caplog
    ):
        _subscribe(service_account, "acme/web-shop", subscribers["carla"], subscribers["bruno"])
        _subscribe(service_account, "acme/shared", subscribers["fay"])
        run = _run(service_account, repo_id="acme/web-shop", session=session)

        with caplog.at_level(logging.WARNING, logger="daiv.notifications"):
            Run.objects.finish(run, RunStatus.WAITING_INPUT, finished_at=timezone.now())

        assert _members(run) == {"carla"}
        assert not is_fallback(run)
        assert not RunAudience.objects.filter(fallback=True).exists()
        assert not [r for r in caplog.records if r.name == "daiv.notifications"]

    def test_a_subscriber_deactivated_before_the_run_ends_is_left_out(
        self, people, service_account, subscribers, session
    ):
        _subscribe(service_account, "acme/web-shop", subscribers["carla"])
        subscribers["carla"].is_active = False
        subscribers["carla"].save(update_fields=["is_active"])
        run = _run(service_account, repo_id="acme/web-shop", session=session)

        Run.objects.finish(run, RunStatus.FAILED, finished_at=timezone.now())

        assert _members(run) == {"ana", "dora"}
        assert is_fallback(run)

    def test_a_subscriber_who_cant_read_the_main_or_an_extra_repository_is_left_out(
        self, people, service_account, subscribers, session
    ):
        gil, hal = _person("gil"), _person("hal")
        for repo_id in ("acme/web-shop", "acme/vendor"):
            _grant(gil, repo_id, "write")
        for repo_id in ("acme/shared", "acme/vendor"):
            _grant(hal, repo_id, "write")
        _subscribe(service_account, "acme/web-shop", gil, hal)
        run = _run(service_account, repo_id="acme/web-shop", session=session)

        Run.objects.finish(run, RunStatus.FAILED, finished_at=timezone.now())

        assert _members(run) == {"ana", "dora"}
        assert is_fallback(run)

    def test_a_main_repository_no_longer_on_the_list_falls_back_to_every_active_admin(
        self, people, service_account, subscribers, session
    ):
        _subscribe(service_account, "acme/web-shop", subscribers["carla"])
        _subscribe(service_account, "acme/shared", subscribers["carla"])
        ServiceAccountRepository.objects.remove(service_account, "acme/web-shop")
        run = _run(service_account, repo_id="acme/web-shop", session=session)

        Run.objects.finish(run, RunStatus.FAILED, finished_at=timezone.now())

        assert _members(run) == {"ana", "dora"}
        assert is_fallback(run)

    def test_a_subscription_on_the_other_platform_or_of_a_service_account_counts_for_nothing(
        self, people, service_account, subscribers, session, platform
    ):
        other = GitPlatform.GITHUB if platform == GitPlatform.GITLAB else GitPlatform.GITLAB
        elsewhere = ServiceAccountRepository.objects.create(
            service_account=service_account, provider=other.value, repo_id="acme/web-shop"
        )
        elsewhere.subscribers.add(subscribers["carla"])
        repo_ids = {"acme/web-shop", "acme/shared", "acme/vendor"}
        for repo_id in repo_ids:
            RepositoryCatalog.objects.create(provider=platform.value, slug=repo_id, synced_at=timezone.now())
            _subscribe(service_account, repo_id)
        _subscribe(service_account, "acme/web-shop", service_account)
        run = _run(service_account, repo_id="acme/web-shop", session=session)

        Run.objects.finish(run, RunStatus.FAILED, finished_at=timezone.now())

        assert viewable_repo_ids(service_account, repo_ids) == repo_ids
        assert _members(run) == {"ana", "dora"}


@pytest.mark.django_db
class TestWhyLines:
    def test_a_subscriber_and_a_fallback_admin_each_read_why(self, service_account):
        assert subscriber_line(service_account, "acme/web-shop") == (
            "You get RT's runs on acme/web-shop because an admin subscribed you."
        )
        assert fallback_line(service_account, "acme/infra") == (
            "No subscriber of acme/infra can read it, so every admin got this. Add a subscriber on RT's page."
        )
        assert fallback_line(service_account, "acme/infra, acme/web", many=True) == (
            "No subscriber of acme/infra, acme/web can read them, so every admin got this. Add a subscriber on RT's "
            "page."
        )

    def test_a_reader_who_cant_write_learns_that_answering_needs_write_access(self, people, service_account):
        carla, bruno = _person("carla"), _person("bruno")
        _grant(carla, "acme/web-shop", "write")
        _grant(bruno, "acme/web-shop", "read")
        subscribed = "You get RT's runs on acme/web-shop because an admin subscribed you."

        assert reader_why(service_account, "acme/web-shop", carla, fallback=False) == subscribed
        assert reader_why(service_account, "acme/web-shop", bruno, fallback=False) == (
            f"{subscribed} You can read this session; answering needs write access."
        )
        assert reader_why(service_account, "acme/web-shop", people["ana"], fallback=True) == fallback_line(
            service_account, "acme/web-shop"
        )
