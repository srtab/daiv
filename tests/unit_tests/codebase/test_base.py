import pytest

from codebase.base import Deadline, HistoryAccount, Job
from codebase.exceptions import TurnOver
from tests.unit_tests.codebase.history import BOT, START, authorship, commit


def test_job_is_failed_when_status_is_failed():
    """Test that is_failed returns True when job status is 'failed'."""
    job = Job(id=1, name="test-job", status="failed", stage="test", allow_failure=False)
    assert job.is_failed() is True


def test_job_is_failed_when_status_is_not_failed():
    """Test that is_failed returns False when job status is not 'failed'."""
    job = Job(id=1, name="test-job", status="success", stage="test", allow_failure=False)
    assert job.is_failed() is False


class TestDeadline:
    def test_it_passes_once_its_seconds_are_over(self):
        now = [100.0]
        deadline = Deadline(30, clock=lambda: now[0])

        now[0] = 129.9
        deadline.check()
        now[0] = 130.0
        with pytest.raises(TurnOver):
            deadline.check()


class TestBotIdentity:
    @pytest.mark.parametrize(
        ("name", "email", "expected"),
        [
            pytest.param("Anyone", "BOT@example.com", True, id="its email"),
            pytest.param("daiv-bot", "elsewhere@example.com", True, id="its name with another email"),
            pytest.param("daiv", "daiv@3f2a9c81d0b7", True, id="the image's user in a container"),
            pytest.param("Daiv", "daiv@example.com", False, id="a person called Daiv"),
            pytest.param("daiv", "daiv@example.com", False, id="a person whose git name is daiv"),
            pytest.param("DAIV-BOT", "someone@example.com", False, id="another case of its name"),
            pytest.param("Ada", "", False, id="no email"),
        ],
    )
    def test_it_recognizes_its_own_commits_alone(self, name, email, expected):
        assert BOT.wrote(name, email) is expected


class TestAuthorship:
    def test_it_counts_each_authors_commits_and_keeps_daivs(self):
        account = HistoryAccount(uid="7", username="ada")
        found = authorship(
            commit("a", email="Ada@Example.com", account=account),
            commit("b", is_merge=True),
            commit("c", name="Ada L."),
            commit("d", name="daiv-bot", email="bot@example.com"),
        )

        assert [
            (author.name, author.email, author.is_daiv, author.commits, author.merge_commits, author.account)
            for author in found.authors
        ] == [
            ("Ada", "ada@example.com", False, 2, 1, account),
            ("Ada L.", "ada@example.com", False, 1, 0, None),
            ("daiv-bot", "bot@example.com", True, 1, 0, None),
        ]
        assert [(daiv.sha, daiv.authored_at) for daiv in found.daiv_commits] == [("d", START)]
