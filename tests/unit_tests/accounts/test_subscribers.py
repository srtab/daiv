from unittest.mock import patch

from django.utils import timezone

import pytest
from allauth.socialaccount.models import SocialAccount

from accounts.models import Role, User
from accounts.subscribers import RepositorySubscribers
from codebase.base import GitPlatform
from codebase.conf import settings as codebase_settings
from codebase.models import RepositoryAccess, ServiceAccountRepository


def _person(username: str, name: str, *, level: str | None = None, linked: bool = True, **fields) -> User:
    person = User.objects.create_user(username=username, email=f"{username}@test.com", name=name, **fields)
    if linked:
        SocialAccount.objects.create(user=person, provider=codebase_settings.CLIENT.value, uid=f"uid-{username}")
    if level is not None:
        RepositoryAccess.objects.create(
            provider=codebase_settings.CLIENT.value,
            uid=f"uid-{username}",
            username=username,
            repo_id="acme/web-shop",
            access_level=level,
            synced_at=timezone.now(),
        )
    return person


@pytest.fixture
def web_shop(service_account):
    return ServiceAccountRepository.objects.create(
        service_account=service_account, provider=codebase_settings.CLIENT.value, repo_id="acme/web-shop"
    )


@pytest.mark.django_db
class TestChips:
    def test_each_chip_tags_what_its_subscriber_can_do_now_by_name(self, web_shop, admin_user):
        carla = _person("carla", "Carla Mendes", level="write")
        bruno = _person("bruno", "Bruno Reis", level="read")
        dinis = _person("dinis", "Dinis Sá")
        eva = _person("eva", "Eva Rocha", level="read", is_active=False)
        web_shop.subscribers.add(eva, dinis, carla, bruno, admin_user)

        chips = RepositorySubscribers(web_shop).chips()

        assert [(chip["name"], chip["tag"], chip["warn"]) for chip in chips] == [
            ("admin", "", False),
            ("Bruno Reis", "read-only", False),
            ("Carla Mendes", "", False),
            ("Dinis Sá", "can't read now", True),
            ("Eva Rocha", "inactive", True),
        ]
        assert chips[2] == {
            "id": carla.pk,
            "name": "Carla Mendes",
            "initials": "CM",
            "color_index": chips[2]["color_index"],
            "tag": "",
            "warn": False,
        }

    def test_one_with_no_linked_account_cant_read_now(self, web_shop):
        bernardo = _person("bernardo", "Bernardo Lima", linked=False)
        web_shop.subscribers.add(bernardo)

        [chip] = RepositorySubscribers(web_shop).chips()

        assert (chip["tag"], chip["warn"]) == ("can't read now", True)

    def test_an_inactive_person_who_cant_read_is_inactive(self, web_shop):
        eva = _person("eva", "Eva Rocha", is_active=False)
        web_shop.subscribers.add(eva)

        [chip] = RepositorySubscribers(web_shop).chips()

        assert (chip["tag"], chip["warn"]) == ("inactive", True)


@pytest.mark.django_db
class TestCandidates:
    @pytest.fixture(params=[GitPlatform.GITLAB, GitPlatform.GITHUB], ids=str)
    def platform(self, request):
        with patch.object(codebase_settings, "CLIENT", request.param):
            yield request.param

    def test_people_who_cant_read_are_listed_greyed_with_why(self, platform, web_shop, service_account):
        bruno = _person("bruno", "Bruno Reis", level="read")
        brenda = _person("brenda", "Brenda Lopes")
        bernardo = _person("bernardo", "Bernardo Lima", linked=False)
        bia = _person("bia", "Bia Costa", level="write")

        candidates = RepositorySubscribers(web_shop).candidates("b", exclude=[], limit=10)

        unlinked = "No GitHub account linked" if platform == GitPlatform.GITHUB else "No GitLab account linked"
        assert [(c.user, c.selectable, c.hint, c.reason) for c in candidates] == [
            (bernardo, False, "", unlinked),
            (bia, True, "bia@test.com", ""),
            (brenda, False, "", "Can't read acme/web-shop"),
            (bruno, True, "bruno@test.com · read-only", ""),
        ]

    def test_service_accounts_inactive_people_subscribers_and_the_excluded_are_left_out(
        self, web_shop, service_account
    ):
        _person("bruno", "Bruno Reis", level="read", is_active=False)
        bia = _person("bia", "Bia Costa", level="write")
        bea = _person("bea", "Bea Silva", level="write")
        web_shop.subscribers.add(bia)
        boris = _person("boris", "Boris", level="write", role=Role.ADMIN)

        candidates = RepositorySubscribers(web_shop).candidates("b", exclude=[bea.pk], limit=10)

        assert [c.user for c in candidates] == [boris]
        assert not RepositorySubscribers(web_shop).candidates("rt", exclude=[], limit=10)

    def test_a_selectable_candidates_chip_is_the_one_the_page_shows(self, web_shop):
        bruno = _person("bruno", "Bruno Reis", level="read")

        [candidate] = RepositorySubscribers(web_shop).candidates("bruno", exclude=[], limit=10)

        assert candidate.chip() == RepositorySubscribers.chip(bruno, candidate.standing)
        assert candidate.chip()["tag"] == "read-only"
