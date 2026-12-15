import uuid

import pytest
from sessions.continuation import Continuation
from sessions.models import Session, SessionOrigin

from accounts.models import Role, User
from tests.unit_tests.sessions.conftest import grant_access, subscribe

WEB_SHOP = "acme/web-shop"


def _person(username: str, *, name: str = "", role: str = Role.MEMBER) -> User:
    email = f"{username}@test.com"
    return User.objects.create_user(username=username, email=email, password="x", name=name, role=role)  # noqa: S106


def _session(user: User | None, origin: str = SessionOrigin.MCP_JOB) -> Session:
    return Session.objects.create(thread_id=str(uuid.uuid4()), origin=origin, repo_id=WEB_SHOP, user=user)


def _continuation(session: Session, user: User, *, runnable=(WEB_SHOP,), extras=()) -> Continuation:
    return Continuation(session, user, repo_ids=[session.repo_id, *extras], runnable=set(runnable))


@pytest.mark.django_db
class TestContinuation:
    def test_a_subscriber_who_writes_it_answers_as_themselves(self, service_account):
        carla = _person("carla")
        grant_access(carla, WEB_SHOP)
        subscribe(service_account, WEB_SHOP, carla)

        continuation = _continuation(_session(service_account), carla)

        assert (continuation.allowed, continuation.runs_as_you, continuation.read_only_reason) == (True, True, "")

    def test_an_admin_answers_a_service_account_s_session_as_themselves(self, service_account, admin_user):
        continuation = _continuation(_session(service_account), admin_user)

        assert (continuation.allowed, continuation.runs_as_you) == (True, True)

    def test_an_owner_answers_their_own_session_as_themselves_without_the_note(self):
        dora = _person("dora")

        continuation = _continuation(_session(dora, SessionOrigin.CHAT), dora)

        assert (continuation.allowed, continuation.runs_as_you) == (True, False)

    def test_a_subscriber_who_only_reads_it_is_told_which_repository_needs_write(self, service_account):
        bruno = _person("bruno")
        grant_access(bruno, WEB_SHOP, "read")
        subscribe(service_account, WEB_SHOP, bruno)

        continuation = _continuation(_session(service_account), bruno, runnable=())

        assert continuation.allowed is False
        assert continuation.read_only_reason == (
            "You can read this session. Answering it needs write access to acme/web-shop."
        )

    @pytest.mark.parametrize(
        ("extras", "listed"),
        [
            (["acme/shared"], "acme/web-shop and acme/shared"),
            (["acme/a", "acme/b"], "acme/web-shop, acme/a and acme/b"),
        ],
    )
    def test_an_owner_who_lost_write_is_told_every_repository_that_needs_it(self, extras, listed):
        dora = _person("dora")

        continuation = _continuation(_session(dora, SessionOrigin.CHAT), dora, runnable=(), extras=extras)

        assert continuation.owns is True
        assert continuation.allowed is False
        assert (
            continuation.read_only_reason == f"You can read this session. Answering it needs write access to {listed}."
        )

    def test_an_owner_is_told_only_the_repositories_they_can_t_write(self):
        dora = _person("dora")

        continuation = _continuation(_session(dora, SessionOrigin.CHAT), dora, extras=["acme/shared"])

        assert continuation.unwritable == ["acme/shared"]
        assert continuation.read_only_reason.endswith("needs write access to acme/shared.")

    def test_a_reader_who_does_not_subscribe_is_told_who_can_answer_a_service_account_s_session(self, service_account):
        rui = _person("rui")
        grant_access(rui, WEB_SHOP)
        subscribe(service_account, "acme/shared", rui)

        continuation = _continuation(_session(service_account), rui)

        assert continuation.read_only_reason == (
            "You can read this session. Only RT's subscribers with write access, and admins, can answer it."
        )

    def test_another_person_is_told_the_owner_s_name(self):
        carla, bruno = _person("carla", name="Carla Mendes"), _person("bruno")

        continuation = _continuation(_session(carla, SessionOrigin.CHAT), bruno)

        assert continuation.read_only_reason == "You can read this session. Only Carla Mendes and admins can answer it."

    def test_a_session_nobody_owns_is_for_admins(self, member_user):
        continuation = _continuation(_session(None, SessionOrigin.ISSUE_WEBHOOK), member_user)

        assert continuation.read_only_reason == "You can read this session. Only admins can answer it."

    def test_a_deleted_service_account_s_session_is_for_admins(self, member_user, service_account):
        session = _session(service_account)
        service_account.delete()
        session.refresh_from_db()

        continuation = _continuation(session, member_user)

        assert continuation.read_only_reason == "You can read this session. Only admins can answer it."
