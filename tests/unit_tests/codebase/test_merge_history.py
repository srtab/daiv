"""One turn after another of the merge history sync, against a git platform kept in memory."""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from unittest.mock import Mock

from django.utils import timezone

import pytest
from dashboard.impact import ImpactReport
from github import GithubException
from gitlab.exceptions import GitlabAuthenticationError, GitlabGetError

from codebase.base import Authorship, Deadline, HistoryAccount
from codebase.clients import RepoClient
from codebase.exceptions import PlatformRateLimitedError, RepositoryCodeHiddenError
from codebase.merge_history import MergeHistoryTurn
from codebase.models import (
    DaivCommit,
    HistoryMergeRequest,
    MergeHistoryState,
    MergeHistorySync,
    MergeMetric,
    MergeRequestAuthorship,
    PlatformAccount,
)
from tests.unit_tests.codebase.history import (
    ADA,
    BOT,
    BOT_ACCOUNT,
    DOWN,
    GONE,
    START,
    FakePlatform,
    Project,
    authorship,
    commit,
    item,
    mail,
    report_parts,
)

pytestmark = pytest.mark.django_db


@pytest.fixture
def platform(monkeypatch) -> FakePlatform:
    platform = FakePlatform()
    monkeypatch.setattr(RepoClient, "create_no_wait_instance", lambda: platform)
    return platform


def _turn(platform: FakePlatform, *, seconds: float = 30) -> None:
    MergeHistoryTurn(Deadline(seconds, clock=lambda: platform.now)).run()


def _due() -> None:
    MergeHistorySync.objects.update(due_at=timezone.now())


def _worked_in(platform: FakePlatform, *projects: Project, at: datetime = START) -> None:
    platform.projects += projects
    platform.opened += [(project.path, at) for project in projects]


def test_every_merge_request_is_held_whatever_its_state_and_branch(platform):
    items = [
        item(1, "open", target_branch="release"),
        item(2, "merged", author=BOT_ACCOUNT, assignee=ADA),
        item(3, "closed", author=None),
    ]
    _worked_in(platform, Project(5, "g/a", items))

    _turn(platform)

    held = HistoryMergeRequest.objects.order_by("iid")
    assert list(held.values_list("iid", "state", "target_branch", "author__username", "assignee__username")) == [
        (1, "open", "release", "ada", None),
        (2, "merged", "main", "daiv-bot", "ada"),
        (3, "closed", "main", None, None),
    ]
    sync = MergeHistorySync.objects.complete().get()
    assert (sync.repo_id, sync.platform_id, sync.resume) == ("g/a", 5, "")
    assert sync.synced_at is not None
    assert MergeHistoryState.load().reached_at is not None


def test_a_merge_no_webhook_told_of_is_held_after_the_next_fetch(platform):
    project = Project(5, "g/a", [item(1, "open")])
    _worked_in(platform, project)
    _turn(platform)

    project.items = [item(1, "merged", updated_at=START + timedelta(days=1))]
    _due()
    _turn(platform)

    assert HistoryMergeRequest.objects.get().state == "merged"


def test_a_repository_added_later_goes_as_far_back_as_the_first(platform, settings):
    old = item(1, updated_at=START - timedelta(weeks=50))
    platform.projects = [Project(5, "g/a"), Project(6, "g/late", [old])]
    platform.opened = [("g/a", START), ("g/late", START + timedelta(weeks=20))]

    _turn(platform)

    late = MergeHistorySync.objects.get(repo_id="g/late")
    monday = timezone.localtime(late.history_since, timezone.get_default_timezone())
    assert (monday.date().isoformat(), monday.hour, monday.weekday()) == ("2025-06-09", 0, 0)
    assert late.merge_requests.count() == 1


def test_a_fetch_that_stops_goes_on_from_its_last_page(platform):
    _worked_in(platform, Project(5, "g/a", [item(iid, updated_at=START + timedelta(iid)) for iid in range(5)]))
    platform.commits = {("g/a", iid): Authorship() for iid in range(5)}
    platform.seconds = 5

    _turn(platform)
    [first] = MergeHistorySync.objects.all()
    pages = len(platform.called("page"))
    assert first.resume.startswith(f"{pages}|")
    assert first.backfilled_at is None
    assert not MergeHistorySync.objects.complete().exists()

    platform.seconds = 0
    _turn(platform)

    assert [start for _path, start in platform.called("page")] == [0, 1, 2, 3, 4]
    assert HistoryMergeRequest.objects.count() == 5
    assert MergeHistorySync.objects.complete().exists()


def test_no_call_starts_after_the_turns_thirty_seconds(platform):
    _worked_in(platform, Project(5, "g/a", [item(iid) for iid in range(20)]))
    platform.seconds = 4

    _turn(platform)

    assert platform.calls[-1][-1] < 30 <= platform.now


def test_a_merge_request_seen_twice_is_held_once_as_last_seen(platform):
    _worked_in(platform, Project(5, "g/a", [item(1, "open"), item(1, "merged", updated_at=START + timedelta(1))]))

    _turn(platform)

    assert HistoryMergeRequest.objects.get().state == "merged"


def test_a_renamed_repository_keeps_one_history(platform):
    project = Project(5, "g/old", [item(1)])
    _worked_in(platform, project)
    _turn(platform)

    project.path = "g/new"
    platform.opened.append(("g/new", START + timedelta(1)))
    _due()
    _turn(platform)
    _turn(platform)

    sync = MergeHistorySync.objects.get()
    assert (sync.repo_id, sync.former_repo_ids, sync.merge_requests.count()) == ("g/new", ["g/old"], 1)


def test_a_repository_that_takes_a_freed_path_gets_a_history_of_its_own(platform):
    first, second = Project(5, "g/a", [item(1)]), Project(6, "g/b", [item(2)])
    _worked_in(platform, first, second)
    _turn(platform)

    first.path, second.path = "g/moved", "g/a"
    MergeHistorySync.objects.filter(platform_id=6).update(due_at=timezone.now())
    _turn(platform)

    paths = dict(MergeHistorySync.objects.values_list("platform_id", "repo_id"))
    assert paths == {5: "g/moved", 6: "g/a"}
    former = dict(MergeHistorySync.objects.values_list("platform_id", "former_repo_ids"))
    assert former == {5: ["g/a"], 6: ["g/b"]}
    assert set(HistoryMergeRequest.objects.values_list("sync__platform_id", "iid")) == {(5, 1), (6, 2)}


def test_a_refused_repository_keeps_its_rows_and_lets_the_others_go_on(platform):
    refused = Project(5, "g/a", [item(1)])
    _worked_in(platform, refused)
    _turn(platform)
    refused.refused = GONE
    _worked_in(platform, Project(6, "g/b", [item(2)]))
    _due()

    _turn(platform)

    sync = MergeHistorySync.objects.get(repo_id="g/a")
    assert sync.merge_requests.count() == 1
    assert sync.unreachable_since is not None
    assert timedelta(hours=5) < sync.due_at - timezone.now() < timedelta(hours=7)
    assert [row.repo_id for row in MergeHistorySync.objects.complete()] == ["g/b"]

    refused.refused = None
    _due()
    _turn(platform)
    assert MergeHistorySync.objects.complete().count() == 2


def _refused_for(platform: FakePlatform, project: Project, days: int) -> MergeHistorySync:
    """Have the platform refuse ``project``, as it did ``days`` ago, and run the next turn."""
    project.refused = GONE
    _due()
    _turn(platform)
    MergeHistorySync.objects.filter(platform_id=project.pk).update(
        unreachable_since=timezone.now() - timedelta(days=days)
    )
    _due()
    _turn(platform)
    return MergeHistorySync.objects.get(platform_id=project.pk)


@pytest.mark.parametrize(("days", "held"), [(29, 1), (31, 0)])
def test_a_repository_refused_for_thirty_days_loses_its_history_and_still_counts(platform, days, held):
    project = Project(5, "g/a", [item(1, author=BOT_ACCOUNT)])
    _worked_in(platform, project)
    platform.commits["g/a", 1] = authorship(commit("c1"), commit("d1", "daiv-bot", BOT.email))
    _turn(platform)

    sync = _refused_for(platform, project, days)

    assert sync.merge_requests.count() == held
    assert (MergeRequestAuthorship.objects.count(), DaivCommit.objects.count()) == (2 * held, held)
    assert ImpactReport().coverage.unreachable == 1


@pytest.mark.parametrize("days", [29, 31])
def test_a_refused_repository_daiv_never_worked_in_is_not_counted(platform, days):
    _worked_in(platform, Project(6, "g/b", [item(2, author=BOT_ACCOUNT)]))
    project = Project(5, "g/a", [item(1)])
    platform.projects.append(project)
    MergeHistorySync.objects.track("g/a")
    _turn(platform)

    sync = _refused_for(platform, project, days)

    assert sync.merge_requests.exists() is (days == 29)
    assert ImpactReport().coverage.unreachable == 0


def test_people_known_from_a_deleted_history_only_go_with_it(platform, admin_user):
    bo = HistoryAccount(uid="8", username="bo", name="Bo")
    lost = Project(5, "g/a", [item(1), item(2, author=bo)])
    _worked_in(platform, lost, Project(6, "g/b", [item(3, assignee=ADA, author=None)]))
    platform.commits = {("g/a", 2): authorship(commit("c", "Cy", mail("cy")))}
    _turn(platform)
    for account in PlatformAccount.objects.filter(uid__in=["7", "8"]):
        account.correct(automated=True, by=admin_user)
    PlatformAccount.objects.create(provider="gitlab", uid="1", username="daiv-bot", is_bot_user=True)
    PlatformAccount.objects.create(provider="gitlab", uid="9", removed_at=timezone.now())

    _refused_for(platform, lost, 31)

    accounts = PlatformAccount.objects.platform_accounts()
    assert set(accounts.values_list("uid", "automated_override")) == {("1", None), ("7", True), ("9", None)}
    assert not PlatformAccount.objects.filter(name="Cy").exists()


@pytest.mark.parametrize("by", [ADA, BOT_ACCOUNT])
def test_a_deleted_history_is_fetched_from_the_start_once_access_is_back(platform, by):
    items = [item(iid, author=by, updated_at=START + timedelta(iid)) for iid in range(3)]
    project = Project(5, "g/a", items)
    _worked_in(platform, project)
    _turn(platform)
    _refused_for(platform, project, 31)

    project.refused = None
    platform.seconds = 8
    _due()
    _turn(platform)
    assert MergeHistorySync.objects.get().backfilled_at is None

    platform.seconds = 0
    _turn(platform)
    assert sorted(HistoryMergeRequest.objects.values_list("iid", flat=True)) == [0, 1, 2]
    assert MergeHistorySync.objects.complete().exists()


@pytest.mark.parametrize(
    "answer",
    [DOWN, PlatformRateLimitedError("limit"), GitlabAuthenticationError("401", response_code=401)],
    ids=["outage", "rate limit", "rejected token"],
)
def test_no_other_failure_deletes_a_history(platform, answer):
    project = Project(5, "g/a", [item(1)])
    _worked_in(platform, project)
    _turn(platform)
    MergeHistorySync.objects.update(unreachable_since=timezone.now() - timedelta(days=31))
    project.refused = answer
    _due()

    _turn(platform)

    assert HistoryMergeRequest.objects.count() == 1


def test_a_repository_whose_code_is_hidden_is_refused(platform, caplog):
    project = Project(5, "g/a", [item(1)])
    _worked_in(platform, project)
    _turn(platform)
    platform.get_repository = Mock(side_effect=RepositoryCodeHiddenError("g/a"))
    _due()

    with caplog.at_level(logging.ERROR, logger="daiv.tasks"):
        _turn(platform)

    sync = MergeHistorySync.objects.get()
    assert sync.unreachable_since is not None
    assert sync.merge_requests.count() == 1
    assert not caplog.records


def test_a_repository_that_keeps_failing_does_not_hold_up_the_others(platform, caplog):
    broken = Project(5, "g/a", [item(1)], walk_error=ValueError("unreadable"))
    _worked_in(platform, broken, Project(6, "g/b", [item(2)]))

    with caplog.at_level(logging.ERROR, logger="daiv.tasks"):
        _turn(platform)

    assert [row.repo_id for row in MergeHistorySync.objects.complete()] == ["g/b"]
    waits = MergeHistorySync.objects.get(repo_id="g/a").due_at - timezone.now()
    assert timedelta(minutes=9) < waits < timedelta(minutes=11)
    assert "failed to fetch g/a" in caplog.text


def test_an_outage_ends_the_turn_with_a_warning_and_uses_up_no_try(platform, caplog):
    project = Project(5, "g/a", [item(1)])
    _worked_in(platform, project, Project(6, "g/b", [item(2)]))

    def go_down(*_args, **_kwargs):
        project.refused = DOWN
        raise DOWN

    platform.get_merge_request_authorship = go_down
    with caplog.at_level(logging.WARNING, logger="daiv.tasks"):
        _turn(platform)

    assert HistoryMergeRequest.objects.get().authorship_failures == 0
    assert "the git platform is out" in caplog.text
    assert not [record for record in caplog.records if record.levelno >= logging.ERROR]
    assert MergeHistorySync.objects.order_by("due_at").first().repo_id == "g/b"


def test_a_rate_limit_ends_the_turn(platform):
    _worked_in(platform, Project(5, "g/a", walk_error=PlatformRateLimitedError("limit")), Project(6, "g/b"))

    _turn(platform)

    assert platform.called("repository") == [("g/a",)]
    assert MergeHistorySync.objects.get(repo_id="g/a").due_at <= timezone.now()


def test_commits_that_cannot_be_read_stop_holding_up_the_history(platform):
    _worked_in(platform, Project(5, "g/a", [item(1), item(2)]))
    platform.commits["g/a", 1] = ValueError("unreadable")

    for tries in range(1, 6):
        assert not MergeHistorySync.objects.complete().exists()
        _due()
        _turn(platform)
        assert HistoryMergeRequest.objects.get(iid=1).authorship_failures == tries

    assert MergeHistorySync.objects.complete().exists()
    _due()
    _turn(platform)
    assert platform.called("commits").count(("g/a", 1)) == 5
    assert platform.called("commits").count(("g/a", 2)) == 1


def test_a_new_head_has_its_commits_read_again(platform):
    project = Project(5, "g/a", [item(1)])
    _worked_in(platform, project)
    _turn(platform)

    platform.commits["g/a", 1] = authorship(commit("c2", "Bo", mail("bo")))
    project.items = [item(1, head_sha="rebased", updated_at=START + timedelta(1))]
    _due()
    _turn(platform)

    assert MergeRequestAuthorship.objects.get().name == "Bo"


def test_commits_are_read_only_since_daivs_start(platform):
    before = START - timedelta(weeks=3)
    _worked_in(platform, Project(5, "g/a", [item(1, updated_at=before, authorship=authorship(commit())), item(2)]))

    _turn(platform)

    assert HistoryMergeRequest.objects.count() == 2
    assert set(MergeRequestAuthorship.objects.values_list("merge_request__iid", flat=True)) == {2}


def test_daivs_commits_are_kept_with_their_times(platform):
    squashed = item(1, squash_commit_sha="s", merge_commit_sha="m")
    _worked_in(platform, Project(5, "g/a", [squashed]))
    platform.commits["g/a", 1] = authorship(commit("c1"), commit("d1", "daiv-bot", BOT.email, authored_at=START))

    _turn(platform)

    held = HistoryMergeRequest.objects.get()
    assert (held.squash_commit_sha, held.merge_commit_sha) == ("s", "m")
    assert list(DaivCommit.objects.values_list("sha", "authored_at")) == [("d1", START)]
    rows = MergeRequestAuthorship.objects.order_by("name").values_list("name", "is_daiv", "account__uid")
    assert list(rows) == [("Ada", False, f"email:{mail('ada')}"), ("daiv-bot", True, None)]


def test_an_older_daiv_merge_request_moves_the_start_back(platform):
    older = START - timedelta(weeks=10)
    early = item(1, updated_at=older - timedelta(weeks=51))
    project = Project(5, "g/a", [early, item(2)])
    _worked_in(platform, project)
    _turn(platform)
    assert not HistoryMergeRequest.objects.filter(iid=1).exists()

    platform.opened.append(("g/a", older))
    MergeHistoryState.objects.update(listed_since=timezone.now() - timedelta(days=2))
    _turn(platform)

    assert MergeHistoryState.load().daiv_start == older
    assert HistoryMergeRequest.objects.filter(iid=1).exists()
    assert MergeHistorySync.objects.complete().exists()


def test_the_listing_goes_on_from_the_last_merge_request_until_the_next_day(platform):
    _worked_in(platform, Project(5, "g/a"))
    _turn(platform)
    _turn(platform)
    MergeHistoryState.objects.update(listed_since=timezone.now() - timedelta(days=2))
    _turn(platform)

    assert platform.called("listing") == [(None,), (START,), (None,)]


def test_a_failed_listing_does_not_stop_the_repositories(platform, caplog):
    _worked_in(platform, Project(5, "g/a", [item(1)]))
    _turn(platform)
    platform.project("g/a").items.append(item(2, updated_at=START + timedelta(1)))
    platform.listing_error = DOWN
    _due()

    _turn(platform)

    assert HistoryMergeRequest.objects.count() == 2
    assert "failed to list the bot user's merge requests" in caplog.text


def test_nothing_is_fetched_before_daivs_start_is_known(platform):
    platform.projects = [Project(5, "g/a", [item(1)])]
    MergeHistorySync.objects.track("g/a")

    _turn(platform)

    assert platform.called("repository") == []


def test_a_renamed_default_branch_still_counts(platform):
    project = Project(5, "g/a")
    _worked_in(platform, project)
    MergeMetric.objects.create(
        repo_id="g/a",
        merge_request_iid=1,
        source_branch="x",
        target_branch="master",
        merged_at=START,
        platform="gitlab",
    )
    _turn(platform)
    project.default_branch = "trunk"
    _due()
    _turn(platform)

    assert MergeHistorySync.objects.get().counted_branches == ["main", "master", "trunk"]


def _merged(repo_id: str, iid: int, target_branch: str) -> None:
    MergeMetric.objects.create(
        repo_id=repo_id,
        merge_request_iid=iid,
        source_branch="x",
        target_branch=target_branch,
        merged_at=START,
        platform="gitlab",
    )


def test_a_moved_repository_counts_no_branch_of_the_one_that_took_its_path(platform):
    first, second = Project(5, "g/a"), Project(6, "g/b", default_branch="trunk")
    _worked_in(platform, first, second)
    _turn(platform)
    _merged("g/a", 1, "master")

    first.path = "g/moved"
    platform.opened = [("g/moved", START), ("g/b", START)]
    _due()
    _turn(platform)
    second.path = "g/a"
    platform.opened = [("g/moved", START), ("g/a", START)]
    _merged("g/a", 2, "trunk")
    for _ in range(2):
        _due()
        _turn(platform)

    assert MergeHistorySync.objects.get(platform_id=5).counted_branches == ["main", "master"]


def test_automated_accounts_are_told_apart_and_daivs_never_is(platform):
    accounts = [
        HistoryAccount(uid="20", username="scanner"),
        HistoryAccount(uid="21", username="project_12_bot_ab12"),
        HistoryAccount(uid="22", username="Renovate-Bot"),
        ADA,
        BOT_ACCOUNT,
    ]
    platform.bots = {"20", "1"}
    _worked_in(platform, Project(5, "g/a", [item(iid, author=by) for iid, by in enumerate(accounts)]))

    _turn(platform)

    found = {row.uid: (row.detected_reason, row.is_automated) for row in PlatformAccount.objects.platform_accounts()}
    assert found == {
        "20": ("platform_bot", True),
        "21": ("token_user", True),
        "22": ("dependency_bot", True),
        "7": ("", False),
        "1": ("", False),
    }


def test_a_correction_outlives_the_next_fetch(platform, admin_user):
    project = Project(5, "g/a", [item(1, author=HistoryAccount(uid="20", username="scanner"))])
    platform.bots = {"20"}
    _worked_in(platform, project)
    _turn(platform)
    PlatformAccount.objects.get(uid="20").correct(automated=False, by=admin_user)

    renamed = HistoryAccount(uid="20", username="scanner-2")
    project.items = [item(1, author=renamed, updated_at=datetime.now(UTC))]
    _due()
    _turn(platform)

    scanner = PlatformAccount.objects.get(uid="20")
    assert (scanner.username, scanner.is_automated, scanner.override_by) == ("scanner-2", False, admin_user)
    assert platform.called("account").count(("20",)) == 1


def test_an_unread_account_is_asked_for_once_a_turn(platform, caplog):
    _worked_in(platform, Project(5, "g/a", [item(1), item(2)]))

    def fail(uid):
        platform._call("account", uid)
        raise DOWN

    platform.get_platform_account = fail
    _turn(platform)

    assert platform.called("account") == [("7",)]
    assert HistoryMergeRequest.objects.count() == 2
    assert PlatformAccount.objects.get(uid="7").is_platform_bot is None


def test_an_account_the_platform_refuses_counts_as_no_bot(platform, caplog):
    _worked_in(platform, Project(5, "g/a", [item(1)]))
    platform.accounts["7"] = GitlabGetError("forbidden", response_code=403)

    _turn(platform)

    assert PlatformAccount.objects.get(uid="7").is_platform_bot is False
    assert "failed to read platform account" not in caplog.text


@pytest.mark.parametrize("sign", ["address", "name", "username"])
def test_an_account_unlinked_commits_match_outlives_a_deleted_history(platform, admin_user, sign):
    now = timezone.now()
    recent = now - timedelta(weeks=3)
    lost = Project(5, "g/a", [item(1, author=HistoryAccount(uid="8", username="bo", name="Bo"))])
    held = item(2, author=BOT_ACCOUNT, updated_at=recent)
    _worked_in(platform, lost, Project(6, "g/b", [held]))
    platform.accounts["8"] = HistoryAccount(uid="8", username="bo", name="Bo", email=mail("BO"), is_bot=False)
    name = {"address": "someone", "name": "Bo", "username": "bo"}[sign]
    address = mail("bo") if sign == "address" else mail("x")
    platform.commits = {
        ("g/a", 1): Authorship(),
        ("g/b", 2): authorship(commit("d1", "daiv-bot", BOT.email), commit("c1", name, address)),
    }
    _turn(platform)
    PlatformAccount.objects.get(uid="8").correct(automated=True, by=admin_user)
    lost.refused = GONE
    _due()
    _turn(platform)
    before = report_parts(now)
    assert (before["outcomes"].as_written, before["outcomes"].after_commits) == (1, 0)

    sync = _refused_for(platform, lost, 31)

    assert not sync.merge_requests.exists()
    assert PlatformAccount.objects.get(uid="8").automated_override is True
    assert report_parts(now) == before


@pytest.mark.parametrize(("automated", "outlives"), [(True, True), (None, False)])
def test_a_tool_outlives_a_deleted_history_while_a_linked_commit_has_its_name(
    platform, admin_user, automated, outlives
):
    now = timezone.now()
    lost = Project(5, "g/a", [item(1, author=HistoryAccount(uid="8", username="bo", name="Bo"))])
    held = item(2, author=BOT_ACCOUNT, updated_at=now - timedelta(weeks=3))
    _worked_in(platform, lost, Project(6, "g/b", [held]))
    namesake = HistoryAccount(uid="9", username="bo-2", name="Bo")
    platform.commits = {
        ("g/a", 1): Authorship(),
        ("g/b", 2): authorship(commit("d1", "daiv-bot", BOT.email), commit("c1", "Bo", mail("x"), account=namesake)),
    }
    _turn(platform)
    if automated:
        PlatformAccount.objects.get(uid="8").correct(automated=True, by=admin_user)
    lost.refused = GONE
    _due()
    _turn(platform)
    before = report_parts(now)
    assert before["outcomes"].as_written == (1 if automated else 0)

    _refused_for(platform, lost, 31)

    assert PlatformAccount.objects.filter(uid="8").exists() is outlives
    assert report_parts(now) == before


def test_a_github_error_is_logged_without_the_people_in_its_answer(platform, caplog):
    answer = {
        "data": {"repository": {"author": {"name": "Ada", "email": mail("ada")}}},
        "errors": [{"type": "FORBIDDEN", "message": "Resource not accessible by integration"}],
    }
    project = Project(5, "g/a", [item(1)], walk_error=GithubException(400, answer))
    _worked_in(platform, project)

    _turn(platform)

    assert "GithubException 400 Resource not accessible by integration" in caplog.text
    assert mail("ada") not in caplog.text


def test_an_unexpected_failure_of_the_turn_is_logged_without_its_details(platform, caplog, monkeypatch):
    def fail(_accounts) -> None:
        raise ValueError(mail("ada"))

    _worked_in(platform, Project(5, "g/a", [item(1)]))
    monkeypatch.setattr("codebase.merge_history.AccountStore.delete_left_over", fail)

    _turn(platform)

    [record] = [record for record in caplog.records if "the turn failed" in record.message]
    assert (record.levelno, record.exc_info) == (logging.ERROR, None)
    assert mail("ada") not in caplog.text


def test_no_email_reaches_the_log(platform, caplog):
    _worked_in(platform, Project(5, "g/a", [item(1)]))
    platform.commits["g/a", 1] = ValueError("unreadable")
    platform.get_platform_account = lambda uid: (_ for _ in ()).throw(ValueError("bad account"))

    with caplog.at_level(logging.DEBUG, logger="daiv.tasks"):
        _turn(platform)

    assert caplog.records
    assert "example.com" not in caplog.text
