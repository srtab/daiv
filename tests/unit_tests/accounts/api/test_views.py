import json
from datetime import timedelta
from unittest.mock import patch

from django.test import TestCase
from django.urls import reverse
from django.utils import timezone
from django.utils.http import urlencode

import pytest
from allauth.socialaccount.models import SocialAccount
from bs4 import BeautifulSoup
from notifications.models import RunAudience
from notifications.needs_you import NeedsYou
from sessions.models import Run, RunStatus, Session, SessionOrigin

from accounts.models import APIKey, Kind, Role, User
from codebase.models import RepositoryAccess, RepositoryCatalog, ServiceAccountRepository
from schedules.models import Frequency, ScheduledJob


def _patch(client, account, **payload):
    url = reverse("api:service_account_update", args=[account.pk])
    return client.patch(url, data=json.dumps(payload), content_type="application/json")


@pytest.fixture
def jira(db):
    return User.objects.create(username="service_jira", name="Jira sync", kind=Kind.SERVICE)


@pytest.mark.django_db
class TestServiceAccountUpdate:
    def test_renames_with_the_name_stripped(self, admin_client, service_account):
        response = _patch(admin_client, service_account, name=" RT 2 ")

        assert response.status_code == 200
        assert response.json() == {"name": "RT 2", "is_active": True}
        service_account.refresh_from_db()
        assert service_account.name == "RT 2"

    @pytest.mark.parametrize("name", ["", "   "])
    def test_an_empty_name_keeps_the_saved_one(self, admin_client, service_account, name):
        response = _patch(admin_client, service_account, name=name)

        assert response.status_code == 422
        assert response.json() == {"detail": "Enter a name."}
        service_account.refresh_from_db()
        assert service_account.name == "RT"

    @pytest.mark.parametrize("name", ["RT", "rt"])
    def test_another_service_accounts_name_keeps_the_saved_one(self, admin_client, service_account, jira, name):
        response = _patch(admin_client, jira, name=name)

        assert response.status_code == 422
        assert response.json() == {"detail": "Another service account is named RT."}
        jira.refresh_from_db()
        assert jira.name == "Jira sync"

    def test_its_own_name_in_another_case_is_a_rename(self, admin_client, service_account):
        response = _patch(admin_client, service_account, name="rt")

        assert response.status_code == 200
        assert response.json()["name"] == "rt"

    def test_a_lost_race_is_answered_as_a_duplicate(self, admin_client, service_account, jira):
        with patch("accounts.forms.ServiceAccountNameForm.clean_name", lambda form: form.cleaned_data["name"]):
            response = _patch(admin_client, jira, name="rt")

        assert response.status_code == 422
        assert response.json() == {"detail": "Another service account is named RT."}
        jira.refresh_from_db()
        assert jira.name == "Jira sync"

    def test_deactivates_and_activates(self, admin_client, service_account):
        assert _patch(admin_client, service_account, is_active=False).json() == {"name": "RT", "is_active": False}
        service_account.refresh_from_db()
        assert not service_account.is_active

        assert _patch(admin_client, service_account, is_active=True).json() == {"name": "RT", "is_active": True}
        service_account.refresh_from_db()
        assert service_account.is_active

    @pytest.mark.parametrize(("failing", "expected"), [(True, True), (False, False)])
    def test_switching_an_account_off_or_on_pokes_the_admins_only_while_it_cant_run(
        self, admin_client, admin_user, service_account, failing, expected
    ):
        if failing:
            User.objects.filter(pk=service_account.pk).update(default_model_failing_since=timezone.now())

        for is_active in (False, True):
            with (
                patch("core.ui_events.publisher.notifications_changed") as publish,
                TestCase.captureOnCommitCallbacks(execute=True),
            ):
                assert _patch(admin_client, service_account, is_active=is_active).status_code == 200

            assert ({c.args[0] for c in publish.call_args_list} == {admin_user.pk}) is expected

    def test_switching_an_account_with_an_expiring_key_off_or_on_hides_or_lists_its_item_and_pokes_the_admins(
        self, admin_client, admin_user, service_account
    ):
        dora = User.objects.create_user(username="dora", email="dora@test.com", role=Role.ADMIN)
        _, prefix, hashed = APIKey.objects.key_generator.generate()
        APIKey.objects.create(
            user=service_account,
            name="RT production",
            prefix=prefix,
            hashed_key=hashed,
            expires_at=timezone.now() + timedelta(days=10),
        )

        for is_active, listed in ((False, 0), (True, 1)):
            with (
                patch("core.ui_events.publisher.notifications_changed") as publish,
                TestCase.captureOnCommitCallbacks(execute=True),
            ):
                assert _patch(admin_client, service_account, is_active=is_active).status_code == 200

            assert {c.args[0] for c in publish.call_args_list} == {admin_user.pk, dora.pk}
            assert [NeedsYou(admin).count() for admin in (admin_user, dora)] == [listed, listed]

    def test_switching_an_account_with_a_failing_schedule_off_or_on_hides_or_lists_its_item_and_pokes_the_admins(
        self, admin_client, admin_user, service_account
    ):
        ScheduledJob.objects.create(
            user=service_account,
            name="Nightly",
            prompt="p",
            repos=[{"repo_id": "acme/web-shop", "ref": ""}],
            frequency=Frequency.DAILY,
            failing_since=timezone.now(),
        )

        for is_active, listed in ((False, 0), (True, 1)):
            with (
                patch("core.ui_events.publisher.notifications_changed") as publish,
                TestCase.captureOnCommitCallbacks(execute=True),
            ):
                assert _patch(admin_client, service_account, is_active=is_active).status_code == 200

            assert {c.args[0] for c in publish.call_args_list} == {admin_user.pk}
            assert NeedsYou(admin_user).count() == listed

    def test_a_role_or_email_is_ignored(self, admin_client, service_account):
        response = _patch(admin_client, service_account, role=Role.ADMIN, email="rt@example.com", is_superuser=True)

        assert response.status_code == 200
        service_account.refresh_from_db()
        assert (service_account.role, service_account.email, service_account.is_superuser) == (Role.MEMBER, None, False)

    def test_member_gets_403(self, member_client, service_account):
        response = _patch(member_client, service_account, name="Mine", is_active=False)

        assert response.status_code == 403
        service_account.refresh_from_db()
        assert (service_account.name, service_account.is_active) == ("RT", True)

    def test_a_person_is_404(self, admin_client, member_user):
        response = _patch(admin_client, member_user, name="Renamed", is_active=False)

        assert response.status_code == 404
        member_user.refresh_from_db()
        assert (member_user.name, member_user.is_active) == ("", True)

    def test_signed_out_gets_401(self, client, service_account):
        assert _patch(client, service_account, is_active=False).status_code == 401


@pytest.mark.django_db
def test_saving_needs_the_csrf_token_the_page_hands_out(admin_user, service_account):
    from django.test import Client

    browser = Client(enforce_csrf_checks=True)
    browser.force_login(admin_user)
    page = browser.get(reverse("service_account_detail", args=[service_account.pk]))
    url = reverse("api:service_account_update", args=[service_account.pk])

    refused = browser.patch(url, data={"is_active": False}, content_type="application/json")
    page_init = BeautifulSoup(page.content, "html.parser").find(id="service-account-page-init")
    token = json.loads(page_init.string)["csrfToken"]
    accepted = browser.patch(url, data={"is_active": False}, content_type="application/json", HTTP_X_CSRFTOKEN=token)

    assert (refused.status_code, accepted.status_code) == (403, 200)


def _add(client, account, repo_id):
    url = reverse("api:service_account_repository_add", args=[account.pk])
    return client.post(url, data=json.dumps({"repo_id": repo_id}), content_type="application/json")


def _remove(client, account, repo_id):
    url = reverse("api:service_account_repository_remove", args=[account.pk])
    return client.delete(f"{url}?{urlencode({'repo_id': repo_id})}")


def _catalog(slug, *, provider="gitlab", synced_at=None):
    return RepositoryCatalog.objects.create(
        provider=provider,
        slug=slug,
        name=slug.split("/")[-1],
        default_branch="main",
        html_url=f"https://example/{slug}",
        synced_at=synced_at or timezone.now(),
    )


def _listed(account):
    return list(ServiceAccountRepository.objects.filter(service_account=account).values_list("repo_id", flat=True))


@pytest.mark.django_db
class TestServiceAccountRepositories:
    def test_add_lists_a_catalogued_repository_once(self, admin_client, service_account):
        _catalog("acme/web-shop")

        first = _add(admin_client, service_account, " acme/web-shop ")
        again = _add(admin_client, service_account, "acme/web-shop")

        assert (first.status_code, first.json()) == (
            201,
            {"repo_id": "acme/web-shop", "reachable": True, "subscribers": []},
        )
        assert again.status_code == 201
        assert _listed(service_account) == ["acme/web-shop"]

    @pytest.mark.parametrize("case", ["absent", "stale", "other_provider"])
    def test_add_refuses_a_repository_daiv_cant_reach(self, admin_client, service_account, case):
        if case == "stale":
            _catalog("acme/x", synced_at=timezone.now() - timedelta(hours=25))
        elif case == "other_provider":
            _catalog("acme/x", provider="github")

        response = _add(admin_client, service_account, "acme/x")

        assert (response.status_code, response.json()) == (
            422,
            {"detail": "DAIV can't reach acme/x, so RT can't list it."},
        )
        assert _listed(service_account) == []

    def test_remove_takes_it_off_the_list_and_an_absent_one_is_already_off(self, admin_client, service_account):
        _catalog("acme/web-shop")
        _add(admin_client, service_account, "acme/web-shop")

        removed = _remove(admin_client, service_account, "acme/web-shop")
        absent = _remove(admin_client, service_account, "acme/web-shop")

        assert (removed.status_code, absent.status_code) == (204, 204)
        assert _listed(service_account) == []

    def test_a_repository_id_is_normalised_like_every_other(self, admin_client, service_account):
        _catalog("acme/web-shop")

        added = _add(admin_client, service_account, " /acme/web-shop/ ")
        assert (added.status_code, added.json()["repo_id"]) == (201, "acme/web-shop")
        assert _listed(service_account) == ["acme/web-shop"]

        assert _remove(admin_client, service_account, "/acme/web-shop").status_code == 204
        assert _listed(service_account) == []

    @pytest.mark.parametrize("repo_id", ["", " / ", "a" * 256])
    def test_a_blank_or_overlong_repository_id_is_refused(self, admin_client, service_account, repo_id):
        assert _add(admin_client, service_account, repo_id).status_code == 422
        assert _listed(service_account) == []

    def test_a_member_gets_403(self, member_client, service_account):
        _catalog("acme/web-shop")
        ServiceAccountRepository.objects.create(service_account=service_account, provider="gitlab", repo_id="acme/a")

        assert _add(member_client, service_account, "acme/web-shop").status_code == 403
        assert _remove(member_client, service_account, "acme/a").status_code == 403
        assert _listed(service_account) == ["acme/a"]

    def test_a_person_is_404(self, admin_client, member_user):
        _catalog("acme/web-shop")

        assert _add(admin_client, member_user, "acme/web-shop").status_code == 404
        assert _remove(admin_client, member_user, "acme/web-shop").status_code == 404
        assert not ServiceAccountRepository.objects.exists()


def _subscribe(client, account, repo_id, user_id):
    url = reverse("api:service_account_subscriber_add", args=[account.pk])
    payload = {"repo_id": repo_id, "user_id": user_id}
    return client.post(url, data=json.dumps(payload), content_type="application/json")


def _unsubscribe(client, account, repo_id, user_id):
    url = reverse("api:service_account_subscriber_remove", args=[account.pk])
    return client.delete(f"{url}?{urlencode({'repo_id': repo_id, 'user_id': user_id})}")


def _reader(username: str, name: str, level: str = "write", **fields) -> User:
    person = User.objects.create_user(username=username, email=f"{username}@test.com", name=name, **fields)
    SocialAccount.objects.create(user=person, provider="gitlab", uid=f"uid-{username}")
    if level:
        RepositoryAccess.objects.create(
            provider="gitlab",
            uid=f"uid-{username}",
            username=username,
            repo_id="acme/web-shop",
            access_level=level,
            synced_at=timezone.now(),
        )
    return person


def _subscribers(account) -> list[str]:
    row = ServiceAccountRepository.objects.get(service_account=account, repo_id="acme/web-shop")
    return sorted(row.subscribers.values_list("username", flat=True))


@pytest.mark.django_db
class TestServiceAccountSubscribers:
    @pytest.fixture(autouse=True)
    def web_shop(self, service_account):
        return ServiceAccountRepository.objects.create(
            service_account=service_account, provider="gitlab", repo_id="acme/web-shop"
        )

    def test_add_answers_the_chip_once_and_remove_takes_it_off(self, admin_client, service_account):
        bruno = _reader("bruno", "Bruno Reis", level="read")

        first = _subscribe(admin_client, service_account, "acme/web-shop", bruno.pk)
        again = _subscribe(admin_client, service_account, "acme/web-shop", bruno.pk)

        assert first.status_code == 201
        chip = first.json()
        assert {key: chip[key] for key in ("id", "name", "initials", "tag", "warn")} == {
            "id": bruno.pk,
            "name": "Bruno Reis",
            "initials": "BR",
            "tag": "read-only",
            "warn": False,
        }
        assert (again.status_code, again.json()) == (201, chip)
        assert _subscribers(service_account) == ["bruno"]

        removed = _unsubscribe(admin_client, service_account, "acme/web-shop", bruno.pk)
        absent = _unsubscribe(admin_client, service_account, "acme/web-shop", bruno.pk)

        assert (removed.status_code, absent.status_code) == (204, 204)
        assert _subscribers(service_account) == []

    def test_a_listed_repository_added_again_answers_its_subscribers(self, admin_client, service_account, web_shop):
        _catalog("acme/web-shop")
        web_shop.subscribers.add(_reader("carla", "Carla Mendes"))

        response = _add(admin_client, service_account, "acme/web-shop")

        assert [chip["name"] for chip in response.json()["subscribers"]] == ["Carla Mendes"]

    @pytest.mark.parametrize(
        ("who", "detail"),
        [
            ("unreadable", "Brenda Lopes can't read acme/web-shop, so Brenda Lopes can't subscribe to it."),
            ("inactive", "Eva Rocha is inactive, so Eva Rocha can't subscribe to acme/web-shop."),
            ("service_account", "RT is a service account, so it can't subscribe to acme/web-shop."),
        ],
    )
    def test_a_refusal_says_why(self, admin_client, service_account, who, detail):
        user = {
            "unreadable": lambda: _reader("brenda", "Brenda Lopes", level=""),
            "inactive": lambda: _reader("eva", "Eva Rocha", is_active=False),
            "service_account": lambda: service_account,
        }[who]()

        response = _subscribe(admin_client, service_account, "acme/web-shop", user.pk)

        assert (response.status_code, response.json()) == (422, {"detail": detail})
        assert _subscribers(service_account) == []

    def test_an_unlisted_repository_or_an_unknown_user_is_404(self, admin_client, service_account):
        carla = _reader("carla", "Carla Mendes")

        assert _subscribe(admin_client, service_account, "acme/infra", carla.pk).status_code == 404
        assert _subscribe(admin_client, service_account, "acme/web-shop", 999_999).status_code == 404
        assert _subscribers(service_account) == []

    def test_a_member_gets_403(self, member_client, service_account, web_shop):
        carla = _reader("carla", "Carla Mendes")
        web_shop.subscribers.add(carla)

        assert _subscribe(member_client, service_account, "acme/web-shop", carla.pk).status_code == 403
        assert _unsubscribe(member_client, service_account, "acme/web-shop", carla.pk).status_code == 403
        assert _subscribers(service_account) == ["carla"]

    def test_a_person_is_404(self, admin_client, member_user):
        carla = _reader("carla", "Carla Mendes")

        assert _subscribe(admin_client, member_user, "acme/web-shop", carla.pk).status_code == 404
        assert _unsubscribe(admin_client, member_user, "acme/web-shop", carla.pk).status_code == 404

    @pytest.mark.parametrize("remove", ["repository", "subscriber"])
    def test_a_waiting_question_moves_to_the_admins_and_back_and_pokes_them(
        self, admin_client, admin_user, service_account, web_shop, remove
    ):
        _catalog("acme/web-shop")
        carla = _reader("carla", "Carla Mendes")
        web_shop.subscribers.add(carla)
        session = Session.objects.create(
            thread_id="rt-question", origin=SessionOrigin.API_JOB, repo_id="acme/web-shop", user=service_account
        )
        run = Run.objects.create(
            session=session,
            status=RunStatus.WAITING_INPUT,
            trigger_type=SessionOrigin.API_JOB,
            repo_id="acme/web-shop",
            user=service_account,
        )
        RunAudience.objects.create(run=run, user=carla)

        def moved(*requests) -> tuple[set[int], list[int]]:
            with (
                patch("core.ui_events.publisher.notifications_changed") as publish,
                TestCase.captureOnCommitCallbacks(execute=True),
            ):
                for request in requests:
                    assert request().status_code in (201, 204)
            return {c.args[0] for c in publish.call_args_list}, [NeedsYou(u).count() for u in (carla, admin_user)]

        assert NeedsYou(carla).count() == 1
        if remove == "repository":
            gone = moved(lambda: _remove(admin_client, service_account, "acme/web-shop"))
        else:
            gone = moved(lambda: _unsubscribe(admin_client, service_account, "acme/web-shop", carla.pk))
        back = moved(
            lambda: _add(admin_client, service_account, "acme/web-shop"),
            lambda: _subscribe(admin_client, service_account, "acme/web-shop", carla.pk),
        )

        assert gone == ({carla.pk, admin_user.pk}, [0, 1])
        assert back == ({carla.pk, admin_user.pk}, [1, 0])
