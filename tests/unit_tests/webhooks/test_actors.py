import logging
from unittest.mock import Mock

import pytest
from github import GithubException
from gitlab.exceptions import GitlabGetError
from webhooks.actors import TriggerGate

from codebase.base import RepoAccessLevel, User
from codebase.clients import RepoClient
from codebase.repo_config import RepositoryConfig
from tests.unit_tests.webhooks.conftest import grant

REPO_ID = "group/repo"
ALICE = User(id=7, username="alice")


def gate(config: RepositoryConfig | None = None, client: RepoClient | None = None) -> TriggerGate:
    return TriggerGate(client or Mock(spec=RepoClient), config or RepositoryConfig(), REPO_ID)


@pytest.mark.usefixtures("synced_access")
class TestWithoutAnAllowlist:
    def test_a_developer_may_trigger(self):
        grant(ALICE.id, REPO_ID, RepoAccessLevel.WRITE)

        assert gate().allows(ALICE) is True

    def test_a_reporter_may_not(self):
        grant(ALICE.id, REPO_ID, RepoAccessLevel.READ)

        assert gate().allows(ALICE) is False

    def test_a_guest_or_an_outsider_on_a_public_repository_may_not(self):
        """The access sync records neither: GitLab Guests are below Reporter, and an outsider isn't a member."""
        assert gate().allows(ALICE) is False

    def test_write_access_to_another_repository_does_not_count(self):
        grant(ALICE.id, "group/other", RepoAccessLevel.WRITE)

        assert gate().allows(ALICE) is False


@pytest.mark.usefixtures("synced_access")
class TestWithAnAllowlist:
    def test_a_listed_account_may_trigger_without_a_role(self):
        assert gate(RepositoryConfig(allowed_usernames=["Alice"])).allows(ALICE) is True

    def test_a_developer_who_is_not_listed_may_not(self):
        grant(ALICE.id, REPO_ID, RepoAccessLevel.WRITE)

        assert gate(RepositoryConfig(allowed_usernames=["bob"])).allows(ALICE) is False

    def test_an_allowlist_that_does_not_parse_lets_no_one_trigger(self):
        grant(ALICE.id, REPO_ID, RepoAccessLevel.WRITE)

        assert gate(RepositoryConfig._unreadable()).allows(ALICE) is False


class TestAPlatformFailure:
    def test_a_comment_the_platform_does_not_have_is_a_warning(self, caplog):
        client = Mock(spec=RepoClient)
        client.get_issue_note.side_effect = GitlabGetError("404 Not found", response_code=404)

        with caplog.at_level(logging.WARNING, logger="daiv.webhooks"):
            assert gate(client=client).read_comment(1, 2, on_merge_request=False) is None

        assert [r.levelno for r in caplog.records] == [logging.WARNING]

    def test_any_other_failure_reading_a_comment_is_an_error(self, caplog):
        client = Mock(spec=RepoClient)
        client.get_merge_request_note.side_effect = GithubException(403, {"message": "Forbidden"}, {})

        with caplog.at_level(logging.WARNING, logger="daiv.webhooks"):
            assert gate(client=client).read_comment(1, 2, on_merge_request=True) is None

        assert [r.levelno for r in caplog.records] == [logging.ERROR]

    def test_any_other_failure_reading_who_labeled_an_issue_is_an_error(self, caplog):
        client = Mock(spec=RepoClient)
        client.get_issue_labeler.side_effect = ConnectionError("dns")

        with caplog.at_level(logging.WARNING, logger="daiv.webhooks"):
            assert gate(client=client).issue_actor(1, opened=False) is None

        assert [r.levelno for r in caplog.records] == [logging.ERROR]
