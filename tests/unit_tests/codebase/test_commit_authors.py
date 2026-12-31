"""Commit authors matched to git platform accounts when read."""

from __future__ import annotations

import pytest

from codebase.commit_authors import CommitAuthors
from codebase.models import MergeHistorySync
from tests.unit_tests.codebase.history import account, author, commits_by, mail, merge_request

pytestmark = pytest.mark.django_db


@pytest.fixture
def bot():
    return account("1", "daiv-bot", is_bot_user=True)


@pytest.fixture
def sync():
    return MergeHistorySync.objects.create(provider="gitlab", repo_id="g/a")


def _listed() -> list[tuple[str, int]]:
    return [(row.name, row.commits) for row in CommitAuthors().without_account()]


@pytest.mark.parametrize(
    ("name", "email", "uid"),
    [
        pytest.param("Someone", mail("ADA"), "7", id="email of an account"),
        pytest.param("Ada", mail("x"), "7", id="name of one account"),
        pytest.param("ada", mail("x"), "7", id="username of one account"),
        pytest.param("Bo", mail("x"), None, id="name two accounts share"),
        pytest.param("ADA", mail("x"), None, id="another case of the name"),
        pytest.param("", "", None, id="nothing to go by"),
    ],
)
def test_an_author_is_matched_by_email_then_by_a_name_one_account_has(name, email, uid):
    account("7", "ada", name="Ada", email=mail("ada"))
    account("8", "bo", name="Bo")
    account("9", "bo2", name="Bo")
    account("30", name="Ada", provider="github")

    found = CommitAuthors().account_of(name, email)

    assert (found and found.uid) == uid


def test_only_authors_without_an_account_in_daivs_merge_requests_are_listed(bot, sync):
    ada = account("7", "ada", name="Ada", email=mail("ada"))
    account("8", "bo", name="Bo")
    account("9", "bo2", name="Bo")
    rows = {
        email: author(name, email)
        for name, email in [
            ("Ada", mail("home")),
            ("X", mail("ada")),
            ("Bo", mail("bo")),
            ("build", mail("build")),
            ("Merger", mail("m")),
            ("Elsewhere", mail("e")),
        ]
    }
    opened = merge_request(sync, 1, bot)
    commits_by(
        opened,
        [
            (rows[mail("home")], "Ada", mail("home"), 3, 0),
            (rows[mail("ada")], "X", mail("ada"), 3, 0),
            (rows[mail("bo")], "Bo", mail("bo"), 2, 1),
            (rows[mail("build")], "build", mail("build"), 4, 0),
            (rows[mail("m")], "Merger", mail("m"), 2, 2),
        ],
    )
    commits_by(merge_request(sync, 2, bot), [(rows[mail("build")], "build", mail("build"), 5, 1)])
    commits_by(merge_request(sync, 3, ada), [(rows[mail("e")], "Elsewhere", mail("e"), 9, 0)])

    assert _listed() == [("Bo", 1), ("build", 8)]


def test_authors_whose_commits_do_not_count_already_are_not_listed(bot, sync, admin_user):
    account("7", "ci-1", name="CI", email=mail("ci"), automated_override=True)
    account("8", "ci-2", name="CI")
    shared, renovate, corrected = (
        author("CI", mail("other")),
        author("Renovate Bot", mail("r")),
        author("renovate", mail("s")),
    )
    corrected.correct(automated=False, by=admin_user)
    commits_by(
        merge_request(sync, 1, bot),
        [
            (shared, "CI", mail("other"), 1, 0),
            (renovate, "Renovate Bot", mail("r"), 1, 0),
            (corrected, "renovate", mail("s"), 1, 0),
        ],
    )

    assert _listed() == [("renovate", 1)]


def test_a_corrected_author_stays_listed_when_a_tool_has_the_same_name(bot, sync, admin_user):
    account("7", "ci-1", name="CI", automated_override=True)
    account("8", "ci-2", name="CI")
    corrected = author("CI", mail("other"))
    corrected.correct(automated=False, by=admin_user)
    commits_by(merge_request(sync, 1, bot), [(corrected, "CI", mail("other"), 1, 0)])

    assert _listed() == [("CI", 1)]


def test_a_switch_on_one_author_leaves_another_with_the_same_name(bot, sync, admin_user):
    first, second = author("Sam", mail("sam")), author("Sam", mail("sam2"))
    commits_by(merge_request(sync, 1, bot), [(first, "Sam", mail("sam"), 1, 0), (second, "Sam", mail("sam2"), 2, 0)])

    first.correct(automated=True, by=admin_user)

    assert [(row.commits, row.account.is_automated) for row in CommitAuthors().without_account()] == [
        (1, True),
        (2, False),
    ]


def test_an_author_with_an_account_only_under_one_name_keeps_the_other(bot, sync):
    account("7", "ada", name="Ada")
    both = author("Ada", mail("shared"))
    commits_by(merge_request(sync, 1, bot), [(both, "Ada", mail("shared"), 5, 0), (both, "Pair", mail("shared"), 2, 0)])

    assert _listed() == [("Pair", 2)]
