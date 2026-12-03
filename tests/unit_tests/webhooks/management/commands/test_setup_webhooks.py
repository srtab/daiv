from unittest.mock import Mock, call, patch

from django.core.cache import cache
from django.core.management import call_command

import pytest
from webhooks.management.commands.setup_webhooks import RECHECK_INTERVAL

from codebase.clients.base import WebhookSetupResult

callback_url = "https://test.com/api/codebase/callbacks/gitlab/"


def test_setup_webhooks_success(mock_repo_client):
    """Test successful webhook setup for repositories."""
    # Mock repositories
    mock_repo1 = Mock(slug="repo1")
    mock_repo2 = Mock(slug="repo2")
    mock_repo_client.list_repositories.return_value = [mock_repo1, mock_repo2]
    mock_repo_client.set_repository_webhooks.return_value = WebhookSetupResult.CREATED

    # Call the command
    call_command("setup_webhooks", base_url="https://test.com")

    # Verify list_repositories was called with
    mock_repo_client.list_repositories.assert_called_once_with()

    # Verify set_repository_webhooks was called for each repo
    expected_calls = [
        call("repo1", callback_url, enable_ssl_verification=True, secret_token="test_secret", update=False),  # noqa: S106
        call("repo2", callback_url, enable_ssl_verification=True, secret_token="test_secret", update=False),  # noqa: S106
    ]
    assert mock_repo_client.set_repository_webhooks.call_count == 2
    mock_repo_client.set_repository_webhooks.assert_has_calls(expected_calls)


def test_setup_webhooks_with_ssl_disabled(mock_repo_client):
    """Test webhook setup with SSL verification disabled."""
    # Mock single repository
    mock_repo = Mock(slug="repo1")
    mock_repo_client.list_repositories.return_value = [mock_repo]
    mock_repo_client.set_repository_webhooks.return_value = WebhookSetupResult.CREATED

    # Call the command with SSL verification disabled
    call_command("setup_webhooks", base_url="https://test.com", disable_ssl_verification=True)

    # Verify set_repository_webhooks was called with SSL verification disabled
    mock_repo_client.set_repository_webhooks.assert_called_once_with(
        "repo1",
        callback_url,
        enable_ssl_verification=False,
        secret_token="test_secret",  # noqa: S106
        update=False,
    )


def test_setup_webhooks_skips_existing(mock_repo_client):
    """Test that existing webhooks are skipped when update is not set."""
    # Mock repository
    mock_repo = Mock(slug="repo1")
    mock_repo_client.list_repositories.return_value = [mock_repo]
    # Return SKIPPED to simulate skipping existing webhook
    mock_repo_client.set_repository_webhooks.return_value = WebhookSetupResult.SKIPPED

    # Call the command without --update
    call_command("setup_webhooks", base_url="https://test.com")

    # Verify webhook was skipped (no update)
    mock_repo_client.set_repository_webhooks.assert_called_once_with(
        "repo1",
        callback_url,
        enable_ssl_verification=True,
        secret_token="test_secret",  # noqa: S106
        update=False,
    )


def test_setup_webhooks_update_existing(mock_repo_client):
    """Test updating existing webhooks when --update is passed."""
    # Mock repository
    mock_repo = Mock(slug="repo1")
    mock_repo_client.list_repositories.return_value = [mock_repo]
    # Return False to simulate updating existing webhook
    mock_repo_client.set_repository_webhooks.return_value = WebhookSetupResult.UPDATED

    # Call the command with --update
    call_command("setup_webhooks", base_url="https://test.com", update=True)

    # Verify webhook was updated
    mock_repo_client.set_repository_webhooks.assert_called_once_with(
        "repo1",
        callback_url,
        enable_ssl_verification=True,
        secret_token="test_secret",  # noqa: S106
        update=True,
    )


def test_setup_webhooks_no_repositories(mock_repo_client):
    """Test behavior when no repositories are found."""
    # Mock empty repository list
    mock_repo_client.list_repositories.return_value = []

    # Call the command
    call_command("setup_webhooks", base_url="https://test.com")

    # Verify list_repositories was called but set_repository_webhooks was not
    mock_repo_client.list_repositories.assert_called_once_with()
    mock_repo_client.set_repository_webhooks.assert_not_called()


def test_setup_webhooks_with_secret_token(mock_repo_client):
    """Test webhook setup with secret token provided via command line."""
    # Mock repository
    mock_repo = Mock(slug="repo1")
    mock_repo_client.list_repositories.return_value = [mock_repo]
    mock_repo_client.set_repository_webhooks.return_value = WebhookSetupResult.CREATED

    # Call the command with secret token
    call_command("setup_webhooks", base_url="https://test.com", secret_token="test_secret")  # noqa: S106

    # Verify set_repository_webhooks was called with the secret token
    mock_repo_client.set_repository_webhooks.assert_called_once_with(
        "repo1",
        callback_url,
        enable_ssl_verification=True,
        secret_token="test_secret",  # noqa: S106
        update=False,
    )


def test_setup_webhooks_with_repo_id(mock_repo_client):
    """Test webhook setup restricted to a specific repository."""
    # Mock repository
    mock_repo = Mock(slug="group/repo1")
    mock_repo_client.get_repository.return_value = mock_repo
    mock_repo_client.set_repository_webhooks.return_value = WebhookSetupResult.CREATED

    # Call the command with --repo-id
    call_command("setup_webhooks", base_url="https://test.com", repo_id="group/repo1")

    # Verify get_repository was called instead of list_repositories
    mock_repo_client.get_repository.assert_called_once_with("group/repo1")
    mock_repo_client.list_repositories.assert_not_called()

    # Verify set_repository_webhooks was called for the specific repo
    mock_repo_client.set_repository_webhooks.assert_called_once_with(
        "group/repo1",
        callback_url,
        enable_ssl_verification=True,
        secret_token="test_secret",  # noqa: S106
        update=False,
    )


def test_setup_webhooks_with_repo_id_and_update(mock_repo_client):
    """Test webhook setup with both --repo-id and --update."""
    # Mock repository
    mock_repo = Mock(slug="group/repo1")
    mock_repo_client.get_repository.return_value = mock_repo
    mock_repo_client.set_repository_webhooks.return_value = WebhookSetupResult.UPDATED

    # Call the command with --repo-id and --update
    call_command("setup_webhooks", base_url="https://test.com", repo_id="group/repo1", update=True)

    # Verify get_repository was called
    mock_repo_client.get_repository.assert_called_once_with("group/repo1")

    # Verify set_repository_webhooks was called with update=True
    mock_repo_client.set_repository_webhooks.assert_called_once_with(
        "group/repo1",
        callback_url,
        enable_ssl_verification=True,
        secret_token="test_secret",  # noqa: S106
        update=True,
    )


@pytest.fixture
def _empty_cache(db):
    cache.clear()
    yield
    cache.clear()


def _catalog(*slugs: str, provider: str = "gitlab"):
    from django.utils import timezone

    from codebase.models import RepositoryCatalog

    RepositoryCatalog.objects.bulk_create(
        RepositoryCatalog(provider=provider, slug=slug, synced_at=timezone.now()) for slug in slugs
    )


@pytest.mark.usefixtures("_empty_cache")
def test_skip_recently_checked_takes_the_repositories_from_the_catalog(mock_repo_client):
    _catalog("group/repo-b", "group/repo-a")
    _catalog("other/repo-x", provider="github")
    mock_repo_client.set_repository_webhooks.return_value = WebhookSetupResult.SKIPPED

    call_command("setup_webhooks", base_url="https://test.com", skip_recently_checked=True)

    mock_repo_client.list_repositories.assert_not_called()
    assert [c.args[0] for c in mock_repo_client.set_repository_webhooks.call_args_list] == [
        "group/repo-a",
        "group/repo-b",
    ]


@pytest.mark.usefixtures("_empty_cache")
def test_skip_recently_checked_lists_live_when_the_catalog_has_no_repository(mock_repo_client):
    _catalog("other/repo-x", provider="github")
    mock_repo_client.list_repositories.return_value = [Mock(slug="repo1")]
    mock_repo_client.set_repository_webhooks.return_value = WebhookSetupResult.SKIPPED

    call_command("setup_webhooks", base_url="https://test.com", skip_recently_checked=True)

    mock_repo_client.list_repositories.assert_called_once_with()
    assert [c.args[0] for c in mock_repo_client.set_repository_webhooks.call_args_list] == ["repo1"]


@pytest.mark.usefixtures("_empty_cache")
@pytest.mark.parametrize("options", [{}, {"skip_recently_checked": True, "update": True}])
def test_runs_that_check_every_repository_list_them_live(mock_repo_client, options):
    _catalog("group/repo-a")
    mock_repo_client.list_repositories.return_value = [Mock(slug="repo1")]
    mock_repo_client.set_repository_webhooks.return_value = WebhookSetupResult.SKIPPED

    call_command("setup_webhooks", base_url="https://test.com", **options)

    mock_repo_client.list_repositories.assert_called_once_with()
    assert [c.args[0] for c in mock_repo_client.set_repository_webhooks.call_args_list] == ["repo1"]


@pytest.mark.usefixtures("_empty_cache")
def test_skip_recently_checked_skips_repos_checked_within_the_hour(mock_repo_client):
    mock_repo_client.list_repositories.return_value = [Mock(slug="repo1"), Mock(slug="repo2")]
    mock_repo_client.set_repository_webhooks.return_value = WebhookSetupResult.SKIPPED

    call_command("setup_webhooks", base_url="https://test.com", skip_recently_checked=True)
    mock_repo_client.list_repositories.return_value = [Mock(slug="repo1"), Mock(slug="repo2"), Mock(slug="repo3")]
    mock_repo_client.set_repository_webhooks.reset_mock()
    call_command("setup_webhooks", base_url="https://test.com", skip_recently_checked=True)

    assert [c.args[0] for c in mock_repo_client.set_repository_webhooks.call_args_list] == ["repo3"]


@pytest.mark.usefixtures("_empty_cache")
@pytest.mark.parametrize("result", list(WebhookSetupResult))
def test_skip_recently_checked_remembers_every_successful_result(mock_repo_client, result):
    mock_repo_client.list_repositories.return_value = [Mock(slug="repo1")]
    mock_repo_client.set_repository_webhooks.return_value = result

    call_command("setup_webhooks", base_url="https://test.com", skip_recently_checked=True)
    call_command("setup_webhooks", base_url="https://test.com", skip_recently_checked=True)

    assert mock_repo_client.set_repository_webhooks.call_count == 1


@pytest.mark.usefixtures("_empty_cache")
def test_skip_recently_checked_rechecks_once_the_marker_expires(mock_repo_client):
    mock_repo_client.list_repositories.return_value = [Mock(slug="repo1")]
    mock_repo_client.set_repository_webhooks.return_value = WebhookSetupResult.SKIPPED

    with patch("webhooks.management.commands.setup_webhooks.cache.set") as set_marker:
        call_command("setup_webhooks", base_url="https://test.com", skip_recently_checked=True)

    assert set_marker.call_args.kwargs["timeout"] == RECHECK_INTERVAL
    assert RECHECK_INTERVAL == 60 * 60


@pytest.mark.usefixtures("_empty_cache")
def test_skip_recently_checked_rechecks_when_the_callback_url_changes(mock_repo_client):
    mock_repo_client.list_repositories.return_value = [Mock(slug="repo1")]
    mock_repo_client.set_repository_webhooks.return_value = WebhookSetupResult.SKIPPED

    call_command("setup_webhooks", base_url="https://test.com", skip_recently_checked=True)
    call_command("setup_webhooks", base_url="https://other.test.com", skip_recently_checked=True)

    assert mock_repo_client.set_repository_webhooks.call_count == 2


@pytest.mark.usefixtures("_empty_cache")
def test_skip_recently_checked_does_not_remember_a_failed_repo(mock_repo_client):
    mock_repo_client.list_repositories.return_value = [Mock(slug="repo1"), Mock(slug="repo2")]
    mock_repo_client.set_repository_webhooks.side_effect = [WebhookSetupResult.SKIPPED, RuntimeError("boom")]

    with pytest.raises(RuntimeError):
        call_command("setup_webhooks", base_url="https://test.com", skip_recently_checked=True)
    mock_repo_client.set_repository_webhooks.reset_mock(side_effect=True)
    mock_repo_client.set_repository_webhooks.return_value = WebhookSetupResult.SKIPPED
    call_command("setup_webhooks", base_url="https://test.com", skip_recently_checked=True)

    assert [c.args[0] for c in mock_repo_client.set_repository_webhooks.call_args_list] == ["repo2"]


@pytest.mark.usefixtures("_empty_cache")
@pytest.mark.parametrize("options", [{}, {"update": True}, {"repo_id": "repo1"}])
def test_runs_without_skip_recently_checked_check_every_repo(mock_repo_client, options):
    mock_repo_client.list_repositories.return_value = [Mock(slug="repo1")]
    mock_repo_client.get_repository.return_value = Mock(slug="repo1")
    mock_repo_client.set_repository_webhooks.return_value = WebhookSetupResult.SKIPPED

    call_command("setup_webhooks", base_url="https://test.com", skip_recently_checked=True)
    call_command("setup_webhooks", base_url="https://test.com", **options)

    assert mock_repo_client.set_repository_webhooks.call_count == 2


@pytest.mark.usefixtures("_empty_cache")
@pytest.mark.parametrize("options", [{"update": True}, {"repo_id": "repo1"}])
def test_update_and_repo_id_ignore_skip_recently_checked(mock_repo_client, options):
    mock_repo_client.list_repositories.return_value = [Mock(slug="repo1")]
    mock_repo_client.get_repository.return_value = Mock(slug="repo1")
    mock_repo_client.set_repository_webhooks.return_value = WebhookSetupResult.SKIPPED

    call_command("setup_webhooks", base_url="https://test.com", skip_recently_checked=True)
    call_command("setup_webhooks", base_url="https://test.com", skip_recently_checked=True, **options)

    assert mock_repo_client.set_repository_webhooks.call_count == 2
