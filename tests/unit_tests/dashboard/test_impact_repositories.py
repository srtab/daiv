"""The table per repository under the **Impact** block: its figures, its order, and what each row says."""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

import pytest
from allauth.socialaccount.models import SocialAccount
from bs4 import BeautifulSoup
from dashboard.impact import DeliveryState, ImpactReport, Outcomes
from dashboard.impact_cost import CostState
from dashboard.impact_repositories import RepositoryFigures, RepositoryOrder, RepositoryTable
from sessions.models import RunStatus, SessionOrigin

from accounts.models import User
from codebase.base import GitPlatform
from codebase.conf import settings as codebase_settings
from codebase.models import HistoryMergeRequest, MergeHistoryState, MergeHistorySync
from tests.unit_tests.codebase.history import commits_by, mail
from tests.unit_tests.dashboard.factories import NOW, START, History, make_run, make_session, open_impact
from tests.unit_tests.plugins.helpers import text as _words

pytestmark = pytest.mark.django_db

URL = reverse("insights_impact")
TABLE = "impact-repository-table"
LAST_WEEK = datetime(2026, 12, 22, 12, tzinfo=UTC)
BEFORE = datetime(2026, 3, 4, 12, tzinfo=UTC)
YEAR_BEFORE = datetime(2025, 6, 4, 12, tzinfo=UTC)
SEPTEMBER = datetime(2026, 9, 9, 12, tzinfo=UTC)
NOVEMBER = datetime(2026, 11, 18, 12, tzinfo=UTC)
STATEMENT = (
    "Each repository’s delivery is compared with the year before DAIV started there: since DAIV, not because of it."
)


@pytest.fixture
def history():
    history = History()
    history.reach_back_to(YEAR_BEFORE)
    return history


def _add(history: History, repo_id: str, *, started: datetime = START, since: datetime = YEAR_BEFORE, **fields):
    """A repository where DAIV opened its first merge request at ``started``, with a history from ``since``."""
    repo = history.repository(repo_id, worked_in=False, **fields)
    history.merge(started, history.bot, repo=repo, state="closed", merged_at=None, opened_at=started, closed_at=started)
    history.merge(since, repo=repo, target_branch="release")
    return repo


def _finish(history: History, repo, *, closed: int = 0, still_open: int = 0) -> None:
    fields = {"repo": repo, "merged_at": None, "opened_at": SEPTEMBER}
    if closed:
        history.merge(LAST_WEEK, history.bot, times=closed, state="closed", closed_at=LAST_WEEK, **fields)
    if still_open:
        history.merge(LAST_WEEK, history.bot, times=still_open, state="open", **fields)


def _figures(repo_id: str = "g/a") -> RepositoryFigures:
    (row,) = [row for row in ImpactReport(NOW).load().repositories if row.name == repo_id]
    assert row.figures is not None
    return row.figures


def _panel(response) -> BeautifulSoup | None:
    return BeautifulSoup(response.content, "html.parser").select_one("#impact .impact-repositories")


def _cells(client, repo_id: str = "g/a") -> list[str]:
    """The words of each cell of a repository's row, without its label."""
    panel = _panel(open_impact(client))
    assert panel is not None
    for label in panel.select(".impact-table__label"):
        label.extract()
    (row,) = [row for row in panel.select("tbody tr") if _words(row.th) == repo_id]
    return [_words(cell) for cell in row.find_all("td")]


def _names(client, query: str = "", target: str = "") -> list[str]:
    page = BeautifulSoup(open_impact(client, query=query, target=target).content, "html.parser")
    return [_words(name) for name in page.select(".impact-table tbody th")]


class TestOwnStart:
    def test_each_is_compared_from_its_own_start(self, history):
        _add(history, "g/later", started=SEPTEMBER)
        early, later = _figures(), _figures("g/later")

        assert early.periods.baseline.dates == "Jun 9, 2025 – Jun 7, 2026"
        assert later.periods.baseline.dates == "Sep 8, 2025 – Sep 6, 2026"
        assert (early.periods.current, later.periods.current) == (ImpactReport(NOW).periods.current,) * 2

    def test_a_commit_to_someones_merge_request_is_a_start(self, history):
        repo = _add(history, "g/committed", started=SEPTEMBER)
        history.commit(history.merge(LAST_WEEK, repo=repo), "c1", authored_at=SEPTEMBER - timedelta(weeks=4))

        assert _figures("g/committed").periods.daiv_start == SEPTEMBER - timedelta(weeks=4)

    def test_a_start_before_the_instances_reaches_back_no_further_than_the_history(self, history):
        block = ImpactReport(NOW).load()
        repo = _add(history, "g/committed", since=datetime(2025, 6, 10, 12, tzinfo=UTC))
        history.commit(history.merge(LAST_WEEK, repo=repo), "c1", authored_at=START - timedelta(weeks=3))

        baseline = _figures("g/committed").periods.baseline

        assert (baseline.dates, baseline.count) == ("Jun 9, 2025 – May 17, 2026", 49)
        assert ImpactReport(NOW).load().periods == block.periods

    def test_a_start_before_the_whole_history_has_no_baseline(self, history):
        repo = _add(history, "g/committed")
        history.commit(history.merge(LAST_WEEK, repo=repo), "c1", authored_at=START - timedelta(weeks=80))

        figures = _figures("g/committed")

        assert (figures.periods.baseline.count, figures.delivery.state) == (0, DeliveryState.NO_HISTORY)

    def test_a_developer_of_two_repositories_counts_once_in_the_block_and_in_each_row(self, history):
        other = _add(history, "g/other")
        for repo in (history.repo, other):
            history.merge(LAST_WEEK, repo=repo, times=2)

        report = ImpactReport(NOW).load()

        assert (report.delivery.now.merges, report.delivery.now.developer_weeks) == (4, 1)
        rows = [row.figures.delivery.now for row in report.repositories]
        assert [(now.merges, now.developer_weeks) for now in rows] == [(2, 1), (2, 1)]


class TestSameCounting:
    def _seed(self, history) -> None:
        bo = history.person("8", "bo")
        history.merge(BEFORE, times=3)
        history.merge(LAST_WEEK, bo, times=2, daiv=True)
        history.merge(LAST_WEEK, history.bot, daiv=True)
        edited = history.merge(LAST_WEEK, history.bot, daiv=True)
        commits_by(edited, [(bo, "bo", mail("bo"), 1, 0)])
        _finish(history, history.repo, closed=2, still_open=1)
        history.spend(LAST_WEEK, "12")

    def test_the_only_repository_has_the_figures_of_the_block(self, history):
        self._seed(history)

        report = ImpactReport(NOW).load()
        figures = _figures()

        assert figures.outcomes == report.outcomes == Outcomes(1, 1, 2, 2, 0)
        assert (figures.cost.code, figures.cost.changes) == (report.cost.code, report.cost.changes)
        assert str(figures.cost.per_change) == str(report.cost.per_change) == "$3.00"
        assert (figures.delivery.now, figures.delivery.before) == (report.delivery.now, report.delivery.before)
        assert figures.periods == report.periods

    def test_another_repository_changes_nothing_in_a_row(self, history):
        self._seed(history)
        before = _figures()
        other = _add(history, "g/other")
        history.merge(LAST_WEEK, history.bot, repo=other, times=3, daiv=True)
        _finish(history, other, closed=1)
        history.spend(LAST_WEEK, "7", repo_id="g/other", edited_files=None, code_changes=True, unpriced=5)

        assert _figures() == before
        assert ImpactReport(NOW).load().outcomes.not_merged == before.outcomes.not_merged + 1


class TestPeople:
    def _start(self, user, trigger=SessionOrigin.CHAT, *, when=LAST_WEEK, repo_id="g/a", **fields) -> None:
        session = make_session(user, repo_id=repo_id)
        make_run(session, RunStatus.SUCCESSFUL, created_at=when, trigger_type=trigger, **fields)

    def _person(self, name: str) -> User:
        return User.objects.create_user(username=name, email=mail(name))

    def test_only_those_who_started_a_run_themselves_count(self, history):
        ann, ben = self._person("ann"), self._person("ben")
        self._start(ann)
        self._start(ann, SessionOrigin.ISSUE_WEBHOOK)
        self._start(ben, SessionOrigin.API_JOB)
        self._start(User.objects.create_service_account("Integration"), SessionOrigin.API_JOB)
        for trigger in (
            SessionOrigin.SCHEDULE,
            SessionOrigin.DELEGATED_JOB,
            SessionOrigin.DELEGATION_RESUME,
            SessionOrigin.PIPELINE_WEBHOOK,
            SessionOrigin.SUBMODULE_MERGE,
        ):
            self._start(self._person(trigger), trigger)
        self._start(self._person("pipeline"), SessionOrigin.API_JOB, acts_as_user=False)

        assert _figures().people == 2

    @pytest.mark.parametrize(
        "trigger",
        [
            SessionOrigin.CHAT,
            SessionOrigin.UI_JOB,
            SessionOrigin.ISSUE_WEBHOOK,
            SessionOrigin.MR_WEBHOOK,
            SessionOrigin.API_JOB,
            SessionOrigin.MCP_JOB,
        ],
    )
    def test_every_way_a_person_starts_one(self, history, member_user, trigger):
        self._start(member_user, trigger)

        assert _figures().people == 1

    def test_a_user_and_their_platform_account_are_one_person(self, history, member_user):
        SocialAccount.objects.create(user=member_user, provider="gitlab", uid="7")
        self._start(member_user)
        self._start(None, SessionOrigin.ISSUE_WEBHOOK, external_provider="gitlab", external_uid="7")

        assert _figures().people == 1

    def test_tools_are_nobody(self, history):
        history.person("8", "tool", is_platform_bot=True)
        for uid in ("1", "8"):
            self._start(None, SessionOrigin.MR_WEBHOOK, external_provider="gitlab", external_uid=uid)

        assert _figures().people == 0

    @pytest.mark.parametrize(
        ("username", "people"), [("project_12_bot_3f9a", 0), ("Renovate-Bot", 0), ("ci-app[bot]", 0), ("carl", 1)]
    )
    def test_a_tool_the_merge_history_does_not_hold_is_nobody(self, history, username, people):
        fields = {"external_provider": "gitlab", "external_uid": "99", "external_username": username}
        self._start(None, SessionOrigin.MR_WEBHOOK, **fields)

        assert _figures().people == people

    def test_an_administrators_correction_wins_over_the_username(self, history):
        history.person("99", "renovate-bot", automated_override=False)
        fields = {"external_provider": "gitlab", "external_uid": "99", "external_username": "renovate-bot"}
        self._start(None, SessionOrigin.MR_WEBHOOK, **fields)

        assert _figures().people == 1

    def test_the_period_and_the_paths_of_the_repository(self, history):
        MergeHistorySync.objects.filter(pk=history.repo.pk).update(former_repo_ids=["g/was"])
        _add(history, "g/other")
        self._start(self._person("early"), when=datetime(2026, 10, 4, 12, tzinfo=UTC))
        self._start(self._person("late"), when=datetime(2026, 12, 28, 12, tzinfo=UTC))
        self._start(self._person("former"), repo_id="g/was")
        self._start(self._person("elsewhere"), repo_id="g/other")
        self._start(self._person("nowhere"), repo_id="g/unknown")

        assert (_figures().people, _figures("g/other").people) == (1, 1)


class TestOrder:
    def test_the_most_not_merged_comes_first(self, admin_client, history):
        HistoryMergeRequest.objects.filter(state="open").delete()
        history.commit(history.merge(LAST_WEEK), "c1")
        for repo_id, closed, still_open in (("g/four", 1, 3), ("g/eleven", 7, 4), ("g/B-zero", 0, 0)):
            _finish(history, _add(history, repo_id), closed=closed, still_open=still_open)

        assert _names(admin_client) == ["g/eleven", "g/four", "g/a", "g/B-zero"]
        assert _names(admin_client, "?sort=nonsense") == _names(admin_client)

    @pytest.fixture
    def seeded(self, history, member_user):
        """Three repositories with every figure, one with none of its own but who used it, and two left out."""
        for number, (repo_id, cost, merges) in enumerate([("g/x", "3", 3), ("g/y", "9", 1), ("g/z", "3.001", 2)]):
            repo = _add(history, repo_id)
            history.merge(LAST_WEEK, repo=repo, times=merges)
            history.merge(LAST_WEEK, history.bot, repo=repo, daiv=True)
            history.spend(LAST_WEEK, cost, repo_id=repo_id)
            for person in range(number):
                session = make_session(None, repo_id=repo_id)
                fields = {"external_provider": "gitlab", "external_uid": f"5{person}", "created_at": LAST_WEEK}
                make_run(session, RunStatus.SUCCESSFUL, trigger_type=SessionOrigin.MR_WEBHOOK, **fields)
        _add(history, "g/b-gone", unreachable_since=NOW)
        _add(history, "g/b-loading", backfilled_at=None)
        return history

    @pytest.mark.parametrize(
        ("sort", "first", "direction"),
        [
            ("not", ["g/a", "g/x", "g/y", "g/z"], "descending"),
            ("cost", ["g/y", "g/x", "g/z", "g/a"], "descending"),
            ("now", ["g/y", "g/z", "g/x", "g/a"], "ascending"),
            ("people", ["g/z", "g/y", "g/a", "g/x"], "descending"),
            ("name", ["g/a", "g/x", "g/y", "g/z"], "ascending"),
        ],
    )
    def test_each_sort(self, admin_client, seeded, sort, first, direction):
        expected = [*first, "g/b-loading", "g/b-gone"]

        assert _names(admin_client, f"?sort={sort}") == expected
        assert _names(admin_client, f"?sort={sort}", TABLE) == expected

        page = BeautifulSoup(open_impact(admin_client, query=f"?sort={sort}").content, "html.parser")
        (sorted_by,) = page.select("th[aria-sort]")
        assert (sorted_by["aria-sort"], sorted_by.button["value"]) == (direction, sort)
        (chevron,) = page.select(".impact-table thead span")
        assert chevron.find_parent("th") is sorted_by
        assert ("rotate-180" in chevron["class"]) is (direction == "ascending")
        assert page.select_one("#impact-order option[selected]")["value"] == sort
        assert str(RepositoryOrder(sort).label) in _words(page.select_one(".impact-repositories__about"))

    def test_the_headings_keep_the_rest_of_the_address(self, admin_client, history):
        form = _panel(open_impact(admin_client, query="?period=30d&sort=cost")).form

        assert [(field["name"], field["value"]) for field in form.select("input")] == [("period", "30d")]
        assert (form["method"], form["action"]) == ("get", URL)

    @pytest.mark.parametrize(("total", "is_long"), [(10, False), (24, True)])
    def test_a_long_list_can_show_all(self, admin_client, history, total, is_long):
        _add(history, "g/gone", unreachable_since=NOW)
        _add(history, "g/loading", backfilled_at=None)
        for number in range(total - 3):
            _add(history, f"g/r{number}")

        panel = _panel(open_impact(admin_client))

        assert len(panel.select("tbody tr")) == total
        button = panel.select_one(".impact-repositories__all")
        assert (button is not None) is is_long
        assert len(panel.select("tbody tr:not(.impact-table__more)")) == 10
        if button:
            assert _words(button) == "Show all 24 repositories Show the first 10 only"

    def test_a_sort_brings_the_button_for_the_rows_there_are_now(self, admin_client, history):
        for number in range(9):
            _add(history, f"g/r{number}")
        assert "Show all" not in open_impact(admin_client, query="?sort=name", target=TABLE).content.decode()

        _add(history, "g/new")

        response = open_impact(admin_client, query="?sort=name", target=TABLE)
        assert "Show all 11 repositories" in response.content.decode()

    def test_costs_that_look_the_same_go_by_name(self, history):
        for repo_id, cost in (("g/x", "3.001"), ("g/b", "3.004")):
            repo = _add(history, repo_id)
            history.merge(LAST_WEEK, history.bot, repo=repo, daiv=True)
            history.spend(LAST_WEEK, cost, repo_id=repo_id)

        table = RepositoryTable(ImpactReport(NOW).load().repositories, RepositoryOrder.COST)

        assert [row.name for row in table.rows] == ["g/b", "g/x", "g/a"]


class TestRows:
    @pytest.fixture(autouse=True)
    def _nothing_open(self, history):
        """The row starts with DAIV's first merge request closed long ago."""
        opened = HistoryMergeRequest.objects.filter(state="open")
        opened.update(state="closed", closed_at=START)

    def _requests(self, client) -> str:
        return _cells(client)[0]

    def test_what_became_of_the_merge_requests(self, admin_client, history):
        assert self._requests(admin_client) == "0 not merged 0 merged"
        assert not _panel(open_impact(admin_client)).select(".impact-outcome-bar")

        _finish(history, history.repo, closed=7)
        assert self._requests(admin_client) == "7 not merged: 7 closed 0 merged"

        _finish(history, history.repo, still_open=4)
        edited = history.merge(LAST_WEEK, history.bot, daiv=True)
        commits_by(edited, [(history.ada, "ada", "", 1, 0)])
        history.merge(LAST_WEEK, history.bot, times=2, daiv=True)
        assert (
            self._requests(admin_client)
            == "11 not merged: 7 closed, 4 still open 3 merged, 1 after people added commits"
        )
        bar = _panel(open_impact(admin_client)).select_one(".impact-outcome-bar")
        assert [part["style"] for part in bar.select("span")] == ["flex: 2", "flex: 1", "flex: 7", "flex: 4"]
        assert bar["aria-hidden"] == "true"

    def test_only_closed_ones(self, admin_client, history):
        _finish(history, history.repo, closed=3)
        history.spend(LAST_WEEK, "58")

        requests, cost, *_rest = _cells(admin_client)

        assert (requests, cost) == ("3 not merged: 3 closed 0 merged", "$58 spent on code, no merged change")

    @pytest.mark.parametrize(
        ("spend", "merged", "state", "said"),
        [
            ([{"cost": "8.92"}], 2, CostState.PER_CHANGE, "$4.46 2 merged changes"),
            ([{"cost": "4"}, {"cost": "0", "unpriced": 5}], 1, CostState.PER_CHANGE, "at least $4.00 1 merged change"),
            (
                [{"cost": "4"}, {"cost": "1", "edited_files": None}],
                1,
                CostState.PER_CHANGE,
                "at least $4.00 1 merged change",
            ),
            (
                [{"cost": "4"}, {"cost": "0", "unpriced": 5, "edited_files": False}],
                1,
                CostState.PER_CHANGE,
                "$4.00 1 merged change",
            ),
            (
                [{"cost": "58"}, {"cost": "0", "unpriced": 5}],
                0,
                CostState.NOTHING_MERGED,
                "at least $58 spent on code, no merged change",
            ),
            ([], 5, CostState.NO_SPEND, "No cost 5 merged changes, no spend on code"),
            ([], 0, CostState.NO_WORK, "No cost No merged change, no spend on code"),
            ([{"cost": "0", "unpriced": 110}], 5, CostState.NO_PRICE, "No price 5 merged changes"),
            ([{"cost": "0", "unpriced": 110}], 0, CostState.NO_PRICE, "No price No merged change"),
        ],
    )
    def test_each_cost(self, admin_client, history, spend, merged, state, said):
        other = _add(history, "g/other")
        history.merge(LAST_WEEK, history.bot, repo=other, daiv=True)
        history.spend(LAST_WEEK, "2", repo_id="g/other", unpriced=5)
        history.spend(LAST_WEEK, "2", repo_id="g/other", edited_files=None)
        if merged:
            history.merge(LAST_WEEK, history.bot, times=merged, daiv=True)
        for fields in spend:
            history.spend(LAST_WEEK, **fields)

        assert _figures().cost.state == state
        assert _cells(admin_client)[1] == said
        assert "caveat-note" not in str(_panel(open_impact(admin_client)))
        assert "impact-figure__bound" not in str(_panel(open_impact(admin_client)))

    def _delivery(self, client, repo_id: str = "g/later") -> str:
        return _cells(client, repo_id)[2]

    def test_a_comparison(self, admin_client, history):
        history.merge(BEFORE, times=2)
        history.merge(LAST_WEEK, times=3, daiv=True)
        history.merge(LAST_WEEK)

        assert self._delivery(admin_client, "g/a") == (
            "2.0 → to 4.0 3.0 with, 1.0 without Now: 4 merged, about 0.1 developers a week"
            " Before: 2 merged, about 0.0 developers a week"
        )

    def test_a_short_baseline_gives_its_length(self, admin_client, history):
        repo = _add(history, "g/later", started=SEPTEMBER, since=SEPTEMBER - timedelta(weeks=24))
        history.merge(SEPTEMBER - timedelta(weeks=2), repo=repo)
        history.merge(LAST_WEEK, repo=repo)

        assert "Before (23 weeks): 1 merged, about 0.0 developers a week" in self._delivery(admin_client)

    @pytest.mark.parametrize(
        ("started", "history_weeks", "said"),
        [
            (NOVEMBER, 53, "Comparison from Feb 15, 2027 DAIV started here on Nov 18, 2026"),
            (
                NOVEMBER,
                5,
                "No comparison possible DAIV started here on Nov 18, 2026, with only 4 full weeks of history before",
            ),
            (
                NOVEMBER,
                2,
                "No comparison possible DAIV started here on Nov 18, 2026, with only 1 full week of history before",
            ),
            (
                NOVEMBER,
                0,
                "No comparison possible DAIV started here on Nov 18, 2026, with no full week of history before",
            ),
            (SEPTEMBER, 5, "Only 4 full weeks of history before DAIV"),
            (SEPTEMBER, 0, "No full week of history before DAIV"),
            (SEPTEMBER, 53, "No developer active before DAIV"),
        ],
    )
    def test_no_fair_comparison(self, admin_client, history, started, history_weeks, said):
        repo = _add(history, "g/later", started=started, since=started - timedelta(weeks=history_weeks))
        history.merge(LAST_WEEK, repo=repo, times=3)
        if started == SEPTEMBER:
            said = f"3.0 now, no comparison 0.0 with, 3.0 without Now: 3 merged, about 0.1 developers a week {said}"

        assert self._delivery(admin_client) == said

    def test_nobody_active_now(self, admin_client, history):
        history.merge(BEFORE)

        assert self._delivery(admin_client, "g/a") == "No figure No developer active in these weeks"

    def test_repositories_left_out(self, admin_client, history):
        gone = _add(history, "g/gone", unreachable_since=datetime(2026, 12, 3, 12, tzinfo=UTC))
        behind = _add(history, "g/behind", synced_at=datetime(2026, 12, 27, 12, tzinfo=UTC))
        _add(history, "g/loading", backfilled_at=None)
        for repo in (gone, behind):
            _finish(history, repo, closed=20)

        assert _names(admin_client) == ["g/a", "g/behind", "g/loading", "g/gone"]
        fetching = ["History being fetched. No figures until it is complete."]
        assert _cells(admin_client, "g/behind") == _cells(admin_client, "g/loading") == fetching
        assert _cells(admin_client, "g/gone") == [
            "DAIV can no longer reach this repository, since Dec 3, 2026. It was deleted, or DAIV’s access was removed."
        ]

    def test_a_repository_links_to_its_sessions(self, admin_client, history):
        link = _panel(open_impact(admin_client)).select_one("tbody th a")

        assert link["href"] == f"{reverse('session_list')}?repo=g/a&archived=all"

    def test_one_that_lost_its_path_shows_the_last_one_without_a_link(self, admin_client, history):
        MergeHistorySync.objects.filter(pk=history.repo.pk).update(repo_id="id:5", former_repo_ids=["g/old", "g/last"])

        panel = _panel(open_impact(admin_client))

        assert _names(admin_client) == ["g/last"]
        assert not panel.select("tbody a")


class TestPage:
    def test_the_statement_is_above_the_table(self, admin_client, history):
        about = _panel(open_impact(admin_client)).select_one(".impact-repositories__about")

        assert _words(about) == f"Most not merged first. Same 12 weeks as above. {STATEMENT}"
        assert about.find_next("table")

    @pytest.mark.parametrize(
        "change",
        [
            lambda: MergeHistoryState.objects.update(daiv_start=None),
            lambda: MergeHistoryState.objects.update(daiv_start=None, ever_listed=False),
            lambda: MergeHistorySync.objects.update(backfilled_at=None),
            lambda: MergeHistorySync.objects.update(unreachable_since=NOW),
        ],
        ids=["not started", "not listed", "fetching", "out of reach"],
    )
    def test_no_table_without_figures(self, admin_client, history, change):
        change()

        assert ImpactReport(NOW).load().repositories == []
        assert _panel(open_impact(admin_client)) is None

    def test_the_block_fetches_itself_in_the_order_of_the_address(self, admin_client, history):
        MergeHistorySync.objects.update(backfilled_at=None)
        block = BeautifulSoup(open_impact(admin_client, query="?sort=cost").content, "html.parser").find(id="impact")
        assert block["hx-get"] == f"{URL}?sort=cost"

        MergeHistorySync.objects.update(backfilled_at=NOW)
        refreshed = open_impact(admin_client, query="?sort=cost", target="impact")
        assert _panel(refreshed).select_one("th[aria-sort] button")["value"] == "cost"

    def test_sorting_gets_the_table_alone(self, admin_client, history):
        response = open_impact(admin_client, target=TABLE)
        assert not BeautifulSoup(response.content, "html.parser").select("html, #impact, .impact-repositories")

        MergeHistorySync.objects.update(backfilled_at=None)
        response = open_impact(admin_client, target=TABLE)
        assert (response.content, response["HX-Refresh"]) == (b"", "true")

    def test_a_failure_leaves_no_table(self, admin_client, history, caplog):
        with (
            caplog.at_level(logging.ERROR, logger="daiv.dashboard"),
            patch("dashboard.impact.PeopleUsingDaiv", side_effect=RuntimeError("secret-internals")),
        ):
            response = open_impact(admin_client)

        assert "Couldn’t work out these figures" in response.content.decode()
        assert "secret-internals" not in response.content.decode()
        assert _panel(response) is None
        (record,) = [record for record in caplog.records if record.name == "daiv.dashboard"]
        assert (record.levelno, record.exc_info[0]) == (logging.ERROR, RuntimeError)

    def test_nobody_is_named(self, admin_client, history, member_user):
        merged = history.merge(LAST_WEEK, history.bot, daiv=True, assignee=history.ada)
        zed = history.person("987654321", "zz-zed", name="Zz Zed")
        commits_by(merged, [(zed, "Zz Zed", mail("zz-zed"), 1, 0)])
        make_run(make_session(member_user, repo_id="g/a"), RunStatus.SUCCESSFUL, created_at=LAST_WEEK)

        said = str(_panel(open_impact(admin_client))) + repr(ImpactReport(NOW).load().repositories)

        assert _figures().people == 1
        names = ["zz-zed", "Zz Zed", "987654321", "daiv-bot", "username='ada'", member_user.username, member_user.email]
        assert not [name for name in names if name in said]

    def test_a_member_gets_no_table(self, member_client, history):
        assert member_client.get(URL, headers={"HX-Request": "true", "HX-Target": TABLE}).status_code == 403

    def test_github_has_the_same_rows_and_says_pull_requests(self, admin_client, history):
        def seed(history: History) -> None:
            history.merge(BEFORE)
            history.merge(LAST_WEEK, history.bot, daiv=True, assignee=history.ada)
            _finish(history, history.repo, closed=2)
            _add(history, "g/gone", unreachable_since=NOW)
            _add(history, "g/loading", backfilled_at=None)

        seed(history)
        history.spend(LAST_WEEK, "3")
        gitlab = _words(_panel(open_impact(admin_client)))
        github_history = History("github")
        github_history.reach_back_to(YEAR_BEFORE)
        seed(github_history)
        with patch.object(codebase_settings, "CLIENT", GitPlatform.GITHUB):
            github = _words(_panel(open_impact(admin_client)))

        assert "DAIV’s merge requests" in gitlab
        assert github == gitlab.replace("merge request", "pull request")

    def test_the_number_of_queries_does_not_grow(self, history):
        def fill(number: int) -> None:
            repo_id = f"g/r{number}"
            repo = _add(history, repo_id, started=START + timedelta(weeks=number))
            person = history.person(f"9{number}", f"p{number}")
            history.merge(BEFORE, person, repo=repo)
            history.merge(LAST_WEEK, person, repo=repo, daiv=True)
            merged = history.merge(LAST_WEEK, history.bot, repo=repo, daiv=True, assignee=person)
            commits_by(merged, [(person, person.username, "", 1, 0)])
            _finish(history, repo, closed=1, still_open=1)
            history.spend(LAST_WEEK, "1", repo_id=repo_id, model=f"m{number}", unpriced=5)
            history.spend(LAST_WEEK, "1", repo_id=repo_id, edited_files=None)
            user = User.objects.create_user(username=f"u{number}", email=mail(f"u{number}"))
            make_run(make_session(user, repo_id=repo_id), RunStatus.SUCCESSFUL, created_at=LAST_WEEK)

        def queries() -> int:
            with CaptureQueriesContext(connection) as captured:
                report = ImpactReport(NOW).load()
                repr(report.repositories)
            return len(captured)

        fill(0)
        few = queries()
        for number in range(1, 12):
            fill(number)

        assert len(ImpactReport(NOW).load().repositories) == 13
        assert queries() == few
