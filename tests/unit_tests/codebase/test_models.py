from datetime import timedelta
from unittest.mock import patch

from django.utils import timezone

import pytest

from codebase.base import GitPlatform
from codebase.conf import settings as codebase_settings
from codebase.exceptions import RepositoryNotCataloguedError
from codebase.models import RepositoryCatalog, ServiceAccountRepository


def _catalog(slug: str, *, provider: str = "gitlab", synced_at=None) -> RepositoryCatalog:
    return RepositoryCatalog.objects.create(
        provider=provider,
        slug=slug,
        name=slug.split("/")[-1],
        default_branch="main",
        html_url=f"https://example/{slug}",
        synced_at=synced_at or timezone.now(),
    )


@pytest.mark.django_db
class TestServiceAccountRepositoryManager:
    @pytest.mark.parametrize("platform", [GitPlatform.GITLAB, GitPlatform.GITHUB], ids=str)
    def test_add_lists_a_repository_a_fresh_catalog_row_holds_once(self, service_account, platform):
        _catalog("acme/web-shop", provider=platform.value)

        with patch.object(codebase_settings, "CLIENT", platform):
            ServiceAccountRepository.objects.add(service_account, "acme/web-shop")
            ServiceAccountRepository.objects.add(service_account, "acme/web-shop")

        [row] = ServiceAccountRepository.objects.all()
        assert (row.service_account, row.provider, row.repo_id) == (service_account, platform.value, "acme/web-shop")

    @pytest.mark.parametrize("case", ["absent", "stale", "other_provider"])
    def test_add_refuses_a_repository_no_fresh_catalog_row_holds(self, service_account, case):
        if case == "stale":
            _catalog("acme/x", synced_at=timezone.now() - timedelta(hours=25))
        elif case == "other_provider":
            _catalog("acme/x", provider="github")

        with pytest.raises(RepositoryNotCataloguedError) as refused:
            ServiceAccountRepository.objects.add(service_account, "acme/x")

        assert refused.value.repo_id == "acme/x"
        assert not ServiceAccountRepository.objects.exists()

    def test_remove_takes_only_that_repository_off_that_list(self, service_account, member_user):
        for account, slug in ((service_account, "acme/a"), (service_account, "acme/b"), (member_user, "acme/a")):
            ServiceAccountRepository.objects.create(service_account=account, provider="gitlab", repo_id=slug)

        ServiceAccountRepository.objects.remove(service_account, "acme/a")
        ServiceAccountRepository.objects.remove(service_account, "acme/never-listed")

        assert set(ServiceAccountRepository.objects.values_list("service_account", "repo_id")) == {
            (service_account.pk, "acme/b"),
            (member_user.pk, "acme/a"),
        }

    def test_listed_for_ignores_rows_for_the_other_platform(self, service_account):
        ServiceAccountRepository.objects.create(service_account=service_account, provider="gitlab", repo_id="acme/a")
        ServiceAccountRepository.objects.create(service_account=service_account, provider="github", repo_id="acme/b")

        assert list(ServiceAccountRepository.objects.listed_for(service_account).values_list("repo_id", flat=True)) == [
            "acme/a"
        ]

    def test_the_list_goes_with_the_account(self, service_account):
        ServiceAccountRepository.objects.create(service_account=service_account, provider="gitlab", repo_id="acme/a")

        service_account.delete()

        assert not ServiceAccountRepository.objects.exists()
