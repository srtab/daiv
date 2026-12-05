import pytest
from webhooks.actors import may_trigger

from codebase.base import RepoAccessLevel, User
from codebase.repo_config import RepositoryConfig
from tests.unit_tests.webhooks.conftest import grant

REPO_ID = "group/repo"
ALICE = User(id=7, username="alice")


@pytest.mark.django_db
class TestWithoutAnAllowlist:
    def test_a_developer_may_trigger(self, synced_access):
        grant(ALICE.id, REPO_ID, RepoAccessLevel.WRITE)

        assert may_trigger(RepositoryConfig(), REPO_ID, ALICE) is True

    def test_a_reporter_may_not(self, synced_access):
        grant(ALICE.id, REPO_ID, RepoAccessLevel.READ)

        assert may_trigger(RepositoryConfig(), REPO_ID, ALICE) is False

    def test_a_guest_or_an_outsider_on_a_public_repository_may_not(self, synced_access):
        """The access sync records neither: GitLab Guests are below Reporter, and an outsider isn't a member."""
        assert may_trigger(RepositoryConfig(), REPO_ID, ALICE) is False

    def test_write_access_to_another_repository_does_not_count(self, synced_access):
        grant(ALICE.id, "group/other", RepoAccessLevel.WRITE)

        assert may_trigger(RepositoryConfig(), REPO_ID, ALICE) is False


@pytest.mark.django_db
class TestWithAnAllowlist:
    def test_a_listed_account_may_trigger_without_a_role(self, synced_access):
        assert may_trigger(RepositoryConfig(allowed_usernames=["Alice"]), REPO_ID, ALICE) is True

    def test_a_developer_who_is_not_listed_may_not(self, synced_access):
        grant(ALICE.id, REPO_ID, RepoAccessLevel.WRITE)

        assert may_trigger(RepositoryConfig(allowed_usernames=["bob"]), REPO_ID, ALICE) is False

    def test_an_allowlist_that_does_not_parse_lets_no_one_trigger(self, synced_access):
        grant(ALICE.id, REPO_ID, RepoAccessLevel.WRITE)

        assert may_trigger(RepositoryConfig._unreadable(), REPO_ID, ALICE) is False
