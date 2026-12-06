import logging
from unittest.mock import Mock

from django.utils import timezone

import pytest
from github import GithubException
from gitlab.exceptions import GitlabGetError
from webhooks.actors import TriggerGate

from codebase.base import Issue, RepoAccessLevel, User
from codebase.clients import RepoClient
from codebase.conf import settings as codebase_settings
from codebase.models import RepositoryCatalog
from codebase.repo_config import RepositoryConfig
from core.constants import BOT_LABELS
from tests.unit_tests.webhooks.conftest import grant, platform_note

REPO_ID = "group/repo"
ALICE = User(id=7, username="alice")
BOT = User(id=1, username="daiv")


def gate(config: RepositoryConfig | None = None, client: RepoClient | None = None) -> TriggerGate:
    return TriggerGate(client or Mock(spec=RepoClient), config or RepositoryConfig(), REPO_ID)


def catalogue(repo_id: str) -> None:
    """Record ``repo_id`` among the repositories DAIV's account reaches, as the access sync would."""
    RepositoryCatalog.objects.create(provider=codebase_settings.CLIENT.value, slug=repo_id, synced_at=timezone.now())


def stub_client() -> Mock:
    client = Mock(spec=RepoClient)
    client.current_user = BOT
    return client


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


@pytest.mark.django_db
class TestAPlatformFailure:
    def test_a_comment_the_platform_does_not_have_is_a_warning(self, caplog):
        catalogue(REPO_ID)
        client = Mock(spec=RepoClient)
        client.get_issue_note.side_effect = GitlabGetError("404 Not found", response_code=404)

        with caplog.at_level(logging.WARNING, logger="daiv.webhooks"):
            assert gate(client=client).read_comment(1, 2, on_merge_request=False) is None

        assert [r.levelno for r in caplog.records] == [logging.WARNING]

    def test_a_404_on_a_repository_daivs_account_no_longer_reaches_is_an_error(self, caplog):
        """The platform answers 404 for what DAIV's account can't see, even on a public repository."""
        client = Mock(spec=RepoClient)
        client.get_issue_note.side_effect = GitlabGetError("404 Not found", response_code=404)

        with caplog.at_level(logging.WARNING, logger="daiv.webhooks"):
            assert gate(client=client).read_comment(1, 2, on_merge_request=False) is None

        [record] = caplog.records
        assert record.levelno == logging.ERROR
        assert f"{REPO_ID} isn't among the repositories DAIV's account reaches" in record.getMessage()
        client.get_repository.assert_not_called()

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


class TestReadComment:
    def test_an_issue_comment_is_read_from_the_issue(self):
        client = stub_client()
        client.get_issue_note.return_value = note = platform_note(4, "@daiv hi", ALICE, "Issue")

        assert gate(client=client).read_comment(3, 4, on_merge_request=False) is note
        client.get_issue_note.assert_called_once_with(REPO_ID, 3, 4)

    @pytest.mark.parametrize("on_diff", [False, True])
    def test_a_merge_request_comment_is_read_from_the_merge_request(self, on_diff):
        client = stub_client()
        client.get_merge_request_note.return_value = note = platform_note(4, "@daiv hi", ALICE)

        assert gate(client=client).read_comment(3, 4, on_merge_request=True, on_diff=on_diff) is note
        client.get_merge_request_note.assert_called_once_with(REPO_ID, 3, 4, on_diff=on_diff)


class TestIssueActor:
    def test_an_issue_opened_with_a_bot_label_is_its_authors(self):
        client = stub_client()
        client.get_issue.return_value = Issue(iid=3, title="Fix it", author=ALICE)

        assert gate(client=client).issue_actor(3, opened=True) == ALICE
        client.get_issue_labeler.assert_not_called()

    def test_a_bot_label_added_later_is_whoever_added_it(self):
        client = stub_client()
        client.get_issue_labeler.return_value = ALICE

        assert gate(client=client).issue_actor(3, opened=False) == ALICE
        client.get_issue_labeler.assert_called_once_with(REPO_ID, 3, BOT_LABELS)


@pytest.mark.usefixtures("synced_access")
class TestAcceptsComment:
    def test_a_comment_the_platform_did_not_return_is_refused(self):
        assert gate(client=stub_client()).accepts_comment(None, on_merge_request=True) is False

    def test_daivs_own_comment_is_refused(self):
        note = platform_note(4, "Pushed the fix.", BOT)

        assert gate(client=stub_client()).accepts_comment(note, on_merge_request=True) is False

    def test_a_mention_from_an_account_with_write_access_is_accepted(self):
        grant(ALICE.id, REPO_ID, RepoAccessLevel.WRITE)
        note = platform_note(4, "@DAIV please fix", ALICE, "Issue")

        assert gate(client=stub_client()).accepts_comment(note, on_merge_request=False) is True

    def test_a_mention_from_an_account_without_write_access_is_refused(self):
        grant(ALICE.id, REPO_ID, RepoAccessLevel.READ)
        note = platform_note(4, "@daiv please fix", ALICE)

        assert gate(client=stub_client()).accepts_comment(note, on_merge_request=True) is False

    @pytest.mark.parametrize("on_merge_request", [False, True])
    def test_a_comment_without_a_mention_is_accepted_only_on_a_merge_request(self, on_merge_request):
        """On a merge request it is for the owning session to remember, so its author needs no role."""
        note = platform_note(4, "looks good", ALICE)

        assert gate(client=stub_client()).accepts_comment(note, on_merge_request=on_merge_request) is on_merge_request
