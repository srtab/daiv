from datetime import timedelta
from unittest.mock import Mock, patch

from django.core.cache import cache
from django.utils import timezone

import pytest
from webhooks.gitlab.hook_setup import RECHECK_INTERVAL, callback_url, set_unchecked_webhooks

from codebase.clients.base import WebhookSetupResult
from codebase.models import RepositoryCatalog


@pytest.fixture(autouse=True)
def _empty_cache(db):
    cache.clear()
    yield
    cache.clear()


def _catalog(*slugs: str, provider: str = "gitlab", synced_at=None):
    RepositoryCatalog.objects.bulk_create(
        RepositoryCatalog(provider=provider, slug=slug, synced_at=synced_at or timezone.now()) for slug in slugs
    )


def _set(mock_repo_client) -> list[str]:
    return [c.args[0] for c in mock_repo_client.set_repository_webhooks.call_args_list]


def test_takes_the_repositories_from_the_catalog(mock_repo_client):
    _catalog("group/repo-b", "group/repo-a")
    _catalog("other/repo-x", provider="github")
    mock_repo_client.set_repository_webhooks.return_value = WebhookSetupResult.SKIPPED

    set_unchecked_webhooks(enable_ssl_verification=True)

    mock_repo_client.list_repositories.assert_not_called()
    assert _set(mock_repo_client) == ["group/repo-a", "group/repo-b"]


def test_passes_the_ssl_verification_and_the_configured_secret(mock_repo_client):
    _catalog("group/repo-a")
    mock_repo_client.set_repository_webhooks.return_value = WebhookSetupResult.CREATED

    set_unchecked_webhooks(enable_ssl_verification=False)

    mock_repo_client.set_repository_webhooks.assert_called_once_with(
        "group/repo-a",
        callback_url(),
        enable_ssl_verification=False,
        secret_token="test_secret",  # noqa: S106
        update=False,
    )


@pytest.mark.parametrize("catalogued", [{"provider": "github"}, {"synced_at": timezone.now() - timedelta(days=2)}])
def test_lists_live_when_the_catalog_has_no_fresh_repository(mock_repo_client, catalogued):
    _catalog("group/repo-a", **catalogued)
    mock_repo_client.list_repositories.return_value = [Mock(slug="repo1")]
    mock_repo_client.set_repository_webhooks.return_value = WebhookSetupResult.SKIPPED

    set_unchecked_webhooks(enable_ssl_verification=True)

    mock_repo_client.list_repositories.assert_called_once_with()
    assert _set(mock_repo_client) == ["repo1"]


def test_skips_repos_checked_within_the_hour(mock_repo_client):
    _catalog("repo1", "repo2")
    mock_repo_client.set_repository_webhooks.return_value = WebhookSetupResult.SKIPPED

    set_unchecked_webhooks(enable_ssl_verification=True)
    _catalog("repo3")
    mock_repo_client.set_repository_webhooks.reset_mock()
    set_unchecked_webhooks(enable_ssl_verification=True)

    assert _set(mock_repo_client) == ["repo3"]


@pytest.mark.parametrize("result", list(WebhookSetupResult))
def test_remembers_every_successful_result(mock_repo_client, result):
    _catalog("repo1")
    mock_repo_client.set_repository_webhooks.return_value = result

    set_unchecked_webhooks(enable_ssl_verification=True)
    set_unchecked_webhooks(enable_ssl_verification=True)

    assert mock_repo_client.set_repository_webhooks.call_count == 1


def test_remembers_a_repo_for_the_recheck_interval(mock_repo_client):
    _catalog("repo1")
    mock_repo_client.set_repository_webhooks.return_value = WebhookSetupResult.SKIPPED

    with patch("webhooks.gitlab.hook_setup.cache.set") as set_marker:
        set_unchecked_webhooks(enable_ssl_verification=True)

    assert set_marker.call_args.kwargs["timeout"] == RECHECK_INTERVAL == 60 * 60


def test_rechecks_when_the_callback_url_changes(mock_repo_client):
    _catalog("repo1")
    mock_repo_client.set_repository_webhooks.return_value = WebhookSetupResult.SKIPPED

    set_unchecked_webhooks(enable_ssl_verification=True)
    with patch("webhooks.gitlab.hook_setup.callback_url", return_value="https://other.test.com/callback/"):
        set_unchecked_webhooks(enable_ssl_verification=True)

    assert mock_repo_client.set_repository_webhooks.call_count == 2


def test_does_not_remember_a_failed_repo(mock_repo_client):
    _catalog("repo1", "repo2")
    mock_repo_client.set_repository_webhooks.side_effect = [WebhookSetupResult.SKIPPED, RuntimeError("boom")]

    with pytest.raises(RuntimeError):
        set_unchecked_webhooks(enable_ssl_verification=True)
    mock_repo_client.set_repository_webhooks.reset_mock(side_effect=True)
    mock_repo_client.set_repository_webhooks.return_value = WebhookSetupResult.SKIPPED
    set_unchecked_webhooks(enable_ssl_verification=True)

    assert _set(mock_repo_client) == ["repo2"]
