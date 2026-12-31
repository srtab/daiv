"""The Impact view: what its report counts, the states it can be in, and what the page says in each."""

from __future__ import annotations

import logging
import re
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from unittest.mock import patch

from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

import pytest
from allauth.socialaccount.models import SocialAccount
from bs4 import BeautifulSoup
from dashboard.impact import Delivery, DeliveryState, ImpactReport, Outcomes, PeriodDelivery, ReportState
from sessions.models import Run, RunStatus

from accounts.models import User
from codebase.base import GitPlatform
from codebase.conf import settings as codebase_settings
from codebase.models import (
    DaivCommit,
    HistoryMergeRequest,
    MergeHistoryState,
    MergeHistorySync,
    PlatformAccount,
    RepositoryCatalog,
)
from core.models import SiteConfiguration
from tests.unit_tests.codebase.history import author, commits_by, mail
from tests.unit_tests.dashboard.factories import NOW, START, History, make_run, make_session, open_impact
from tests.unit_tests.plugins.helpers import text as _words

pytestmark = pytest.mark.django_db

URL = reverse("insights_impact")
LAST_WEEK = datetime(2026, 12, 22, 12, tzinfo=UTC)
YEAR_BEFORE = datetime(2025, 6, 9, 12, tzinfo=UTC)
BEFORE = datetime(2026, 3, 4, 12, tzinfo=UTC)
SINCE = "Since DAIV, not because of it."


@pytest.fixture
def history():
    history = History()
    history.reach_back_to(YEAR_BEFORE - timedelta(days=5))
    return history


def _report(now: datetime = NOW) -> ImpactReport:
    return ImpactReport(now).load()


def _block(response) -> BeautifulSoup:
    """The block alone, without the table under it."""
    impact = BeautifulSoup(response.content, "html.parser").find(id="impact")
    if table := impact.select_one(".impact-repositories"):
        table.extract()
    return impact


def _text(client, now: datetime = NOW) -> str:
    return _words(_block(open_impact(client, now)))


def _published(user, history: History, iid: int, *, minutes_ago: int = 0, **fields) -> Run:
    defaults = {"merge_request_iid": iid, "publish_status": "opened"}
    session = make_session(user, repo_id=history.repo.repo_id)
    return make_run(session, RunStatus.SUCCESSFUL, minutes_ago=minutes_ago, **(defaults | fields))


def _link(user, uid: str, provider: str = "gitlab") -> None:
    SocialAccount.objects.create(user=user, provider=provider, uid=uid)


class TestFigures:
    def test_the_figures_match_a_hand_count(self, history):
        bo = history.person("8", "bo")
        # Before: 6 merges over 3 developer-weeks. Now: 8 merges, 3 of them with DAIV's code, over 3 developer-weeks.
        history.merge(BEFORE, times=3)
        history.merge(BEFORE, bo)
        history.merge(BEFORE + timedelta(weeks=1), bo, times=2)
        history.merge(LAST_WEEK, times=4)
        history.merge(LAST_WEEK, bo, times=2, daiv=True)
        history.merge(LAST_WEEK - timedelta(weeks=3), daiv=True)
        history.merge(LAST_WEEK - timedelta(weeks=3))

        report = _report()

        assert report.delivery.state == DeliveryState.COMPARED
        assert report.delivery.before == PeriodDelivery(52, merges=6, with_daiv=0, developer_weeks=3)
        assert report.delivery.now == PeriodDelivery(12, merges=8, with_daiv=3, developer_weeks=3)
        assert [str(value) for value in (report.delivery.before.figure, report.delivery.now.figure)] == ["2.0", "2.7"]
        assert (report.periods.current.dates, report.periods.baseline.dates) == (
            "Oct 5 – Dec 27, 2026",
            "Jun 9, 2025 – Jun 7, 2026",
        )

    def test_a_merge_counts_in_the_week_of_the_instances_time_zone(self, history):
        monday = datetime(2026, 10, 4, 23, 30, tzinfo=UTC)
        history.merge(monday)
        history.merge(monday - timedelta(hours=1))
        history.merge(datetime(2026, 12, 28, 0, tzinfo=UTC))

        assert _report().delivery.now.merges == 1

    def test_the_page_uses_the_configured_time_zone(self, history, admin_client):
        history.merge(datetime(2026, 10, 4, 14, 30, tzinfo=UTC), times=5)
        history.merge(datetime(2026, 10, 4, 15, 30, tzinfo=UTC), times=2)
        history.merge(datetime(2026, 12, 27, 15, 30, tzinfo=UTC), times=3)
        history.merge(BEFORE)
        MergeHistoryState.objects.update(reached_at=NOW - timedelta(hours=2))

        with patch.object(SiteConfiguration, "get_cached", return_value=SiteConfiguration(time_zone="Asia/Tokyo")):
            text = _text(admin_client)

        assert "Oct 5 – Dec 27, 2026, 12 full weeks" in text
        assert "Latest 12 weeks: 2 merged" in text
        assert "DAIV hasn’t fetched from GitLab since Dec 30, 2026, 19:00." in text

    @pytest.mark.parametrize(
        ("merges", "with_daiv", "developer_weeks", "shown"),
        [(5, 1, 4, ("1.3", "0.3", "1.0")), (1061, 184, 204, ("5.2", "0.9", "4.3")), (1, 1, 1, ("1.0", "1.0", "0.0"))],
    )
    def test_the_parts_add_up_to_the_total_as_shown(self, merges, with_daiv, developer_weeks, shown):
        period = PeriodDelivery(12, merges, with_daiv, developer_weeks)

        assert (str(period.figure), str(period.figure_with_daiv), str(period.figure_without_daiv)) == shown

    @pytest.mark.parametrize(
        ("developer_weeks", "shown", "is_small"),
        [(18, "1.5", True), (59, "4.9", True), (60, "5.0", False), (119, "9.9", False), (120, "10", False)],
    )
    def test_an_average_below_ten_has_a_decimal(self, developer_weeks, shown, is_small):
        period = PeriodDelivery(12, 1, 0, developer_weeks)

        assert (str(period.developers), period.is_small) == (shown, is_small)

    def test_only_commits_read_at_the_latest_head_are_daivs(self, history):
        history.merge(LAST_WEEK, daiv=True, authorship_sha="older", authorship_failures=5)

        report = _report()

        assert (report.delivery.now.merges, report.delivery.now.with_daiv) == (1, 0)
        assert (report.coverage.unreadable, report.cost.changes.total) == (1, 0)

    def test_the_number_of_queries_does_not_grow(self, history, admin_user):
        def queries() -> int:
            with CaptureQueriesContext(connection) as captured:
                _report()
            return len(captured)

        def fill(number: int) -> None:
            person = history.person(f"2{number:03}", f"user{number}")
            repo = history.repository(f"g/r{number}")
            history.merge(BEFORE, person, repo=repo)
            history.merge(LAST_WEEK, person, repo=repo, daiv=True)
            merged = history.merge(LAST_WEEK, history.bot, daiv=True)
            _published(admin_user, history, merged.iid)
            someone = author(f"Dev {number}", mail(f"dev{number}"))
            commits_by(merged, [(someone, someone.name, someone.email, 1, 0)])
            history.spend(LAST_WEEK, repo_id=repo.repo_id, model=f"model-{number}", unpriced=5)
            history.spend(LAST_WEEK, repo_id=repo.repo_id, edited_files=None)

        fill(0)
        few = queries()
        for number in range(1, 12):
            fill(number)

        assert queries() == few


class TestWhoCounts:
    def _developers(self, history) -> int:
        """Of the last week; someone else is always active a week before."""
        history.merge(LAST_WEEK - timedelta(weeks=1), history.person("99", "other"))
        return _report().delivery.now.developer_weeks - 1

    def test_the_person_who_asked_counts_once(self, history, member_user):
        _link(member_user, "7")
        merged = history.merge(LAST_WEEK, history.bot)
        history.merge(LAST_WEEK)
        _published(member_user, history, merged.iid)

        assert self._developers(history) == 1

    def test_one_who_asked_without_an_account_is_another_person(self, history, member_user):
        merged = history.merge(LAST_WEEK, history.bot)
        history.merge(LAST_WEEK)
        _published(member_user, history, merged.iid)

        assert self._developers(history) == 2

    def test_the_first_run_that_published_wins(self, history, member_user, admin_user):
        _link(member_user, "7")
        merged = history.merge(LAST_WEEK, history.bot)
        history.merge(LAST_WEEK)
        _published(admin_user, history, merged.iid, minutes_ago=30, publish_status="not_published")
        _published(member_user, history, merged.iid, minutes_ago=20)
        _published(admin_user, history, merged.iid, minutes_ago=10, publish_status="pushed")

        assert self._developers(history) == 1

    @pytest.mark.parametrize(
        "fields",
        [
            {"publish_status": "", "code_changes": True},
            {"publish_status": "failed", "code_changes": True, "pushed_sha": "abc"},
            {
                "merge_request_iid": None,
                "publish_status": "",
                "repo_publishes": [{"repository": "g/a", "merge_request_iid": "IID", "status": "opened"}],
            },
            {
                "merge_request_iid": None,
                "publish_status": "",
                "code_changes": True,
                "merge_requests": [{"repo_id": "g/a", "merge_request_id": "IID"}],
            },
        ],
        ids=[
            "older run",
            "draft recovered after a failed publish",
            "another repository of the run",
            "another repository of an older run",
        ],
    )
    def test_every_way_a_run_says_it_published(self, history, member_user, fields):
        iid = history.merge(LAST_WEEK, history.bot, assignee=history.ada).iid
        history.merge(LAST_WEEK)
        lists = {
            name: [{key: iid if value == "IID" else value for key, value in item.items()} for item in items]
            for name, items in fields.items()
            if isinstance(items, list)
        }
        run = _published(member_user, history, iid, **(fields | lists))
        if run.merge_request_iid is None:
            Run.objects.filter(pk=run.pk).update(repo_id="g/main")

        assert self._developers(history) == 2

    def test_a_run_under_an_earlier_path_counts(self, history, member_user):
        merged = history.merge(LAST_WEEK, history.bot)
        _published(member_user, history, merged.iid)
        MergeHistorySync.objects.filter(pk=history.repo.pk).update(repo_id="g/renamed", former_repo_ids=["g/a"])

        assert self._developers(history) == 1

    @pytest.mark.parametrize("renamed_first", [True, False])
    def test_a_run_counts_for_the_repository_that_has_the_path_now(self, history, member_user, renamed_first):
        other = history.repository("g/other")
        renamed, current = (history.repo, other) if renamed_first else (other, history.repo)
        MergeHistorySync.objects.filter(pk=renamed.pk).update(repo_id="g/renamed", former_repo_ids=["g/a"])
        MergeHistorySync.objects.filter(pk=current.pk).update(repo_id="g/a")
        merged = history.merge(LAST_WEEK, history.bot, repo=current)
        _published(member_user, history, merged.iid)

        assert self._developers(history) == 1

    def test_a_run_of_a_repository_left_out_does_not_count_for_the_one_that_had_its_path(self, history, member_user):
        MergeHistorySync.objects.filter(pk=history.repo.pk).update(repo_id="g/renamed", former_repo_ids=["g/a"])
        history.repository("g/a", backfilled_at=None)
        merged = history.merge(LAST_WEEK, history.bot, assignee=history.ada)
        history.merge(LAST_WEEK)
        session = make_session(member_user, repo_id="g/a")
        make_run(session, RunStatus.SUCCESSFUL, merge_request_iid=merged.iid, publish_status="opened")

        assert self._developers(history) == 1

    @pytest.mark.parametrize(
        "fields",
        [
            {"publish_status": "not_published"},
            {"publish_status": "failed"},
            {
                "publish_status": "",
                "repo_publishes": [{"repository": "g/other", "merge_request_iid": 5, "status": "opened"}],
            },
        ],
    )
    def test_a_run_that_published_only_another_repository_did_not_publish_this_one(self, history, member_user, fields):
        merged = history.merge(LAST_WEEK, history.bot, assignee=history.ada)
        history.merge(LAST_WEEK)
        _published(member_user, history, merged.iid, code_changes=True, **fields)

        assert self._developers(history) == 1

    def test_the_assignee_counts_when_no_run_is_known(self, history):
        history.merge(LAST_WEEK, history.bot, assignee=history.ada)
        history.merge(LAST_WEEK)

        assert self._developers(history) == 1

    def test_the_assignee_counts_for_a_service_accounts_run(self, history):
        service = User.objects.create_service_account("Integration")
        merged = history.merge(LAST_WEEK, history.bot, assignee=history.ada)
        history.merge(LAST_WEEK)
        _published(service, history, merged.iid)

        assert self._developers(history) == 1

    def test_nobody_known_adds_a_merge_and_no_developer(self, history):
        history.merge(LAST_WEEK, history.bot, assignee=history.person("8", "tool", is_platform_bot=True))
        history.merge(LAST_WEEK, author=None)

        assert self._developers(history) == 0
        assert _report().delivery.now.merges == 3

    def test_an_external_requester_is_their_platform_account(self, history):
        merged = history.merge(LAST_WEEK, history.bot)
        history.merge(LAST_WEEK)
        _published(None, history, merged.iid, external_provider="gitlab", external_uid="7")

        assert self._developers(history) == 1

    def test_an_external_requester_of_another_platform_is_nobody_here(self, history):
        merged = history.merge(LAST_WEEK, history.bot)
        _published(None, history, merged.iid, external_provider="github", external_uid="7")

        assert self._developers(history) == 0

    def test_a_user_whose_only_account_is_automated_is_no_person(self, history, member_user):
        history.person("8", "tool", is_platform_bot=True)
        _link(member_user, "8")
        merged = history.merge(LAST_WEEK, history.bot, assignee=history.ada)
        history.merge(LAST_WEEK)
        _published(member_user, history, merged.iid)

        assert self._developers(history) == 1

    def test_a_user_with_an_automated_account_and_one_of_their_own_is_one_person(self, history, member_user):
        history.person("8", "tool", is_platform_bot=True)
        _link(member_user, "8")
        _link(member_user, "7")
        merged = history.merge(LAST_WEEK, history.bot)
        history.merge(LAST_WEEK)
        _published(member_user, history, merged.iid)

        assert self._developers(history) == 1

    def test_someone_without_access_counts(self, history):
        history.merge(LAST_WEEK, history.person("500", "outsider"))

        assert self._developers(history) == 1

    def test_a_correction_changes_both_periods(self, history, admin_user):
        updates = history.person("8", "updates")
        for when in (BEFORE, LAST_WEEK):
            history.merge(when, updates, times=5)
            history.merge(when)
            history.merge(when, history.bot)
        before = _report().delivery
        assert (before.before.merges, before.now.merges, before.now.developer_weeks) == (7, 7, 2)

        updates.correct(automated=True, by=admin_user)

        after = _report().delivery
        assert (after.before.merges, after.now.merges, after.now.developer_weeks) == (2, 2, 1)

    def test_the_bot_users_merges_stay_whatever_the_platform_calls_it(self, history):
        PlatformAccount.objects.filter(pk=history.bot.pk).update(is_platform_bot=True, detected_reason="platform_bot")
        history.merge(LAST_WEEK, history.bot, assignee=history.ada)

        report = _report()

        assert (report.delivery.now.merges, report.coverage.automated_accounts) == (1, 0)


class TestBranches:
    def test_only_merges_into_a_counted_branch_count(self, history):
        history.merge(LAST_WEEK, target_branch="develop", times=2)
        history.merge(LAST_WEEK)

        assert _report().delivery.now.merges == 1

    def test_an_earlier_default_branch_keeps_its_merges(self, history):
        history.repo.counted_branches = ["trunk", "stable"]
        history.repo.save()
        history.merge(BEFORE, target_branch="stable")
        history.merge(LAST_WEEK, target_branch="trunk")

        delivery = _report().delivery

        assert (delivery.before.merges, delivery.now.merges) == (1, 1)

    @pytest.mark.parametrize(("counted", "old"), [("main", "master"), ("master", "main")])
    def test_main_and_master_are_one_name(self, history, counted, old):
        history.repo.counted_branches = [counted]
        history.repo.save()
        history.merge(LAST_WEEK, target_branch=old)

        assert _report().delivery.now.merges == 1

    def test_main_counts_only_where_it_is_a_default(self, history):
        history.repo.counted_branches = ["trunk"]
        history.repo.save()
        history.merge(LAST_WEEK, target_branch="main")

        assert _report().delivery.state == DeliveryState.NOBODY_NOW


class TestPeriods:
    MONDAY = datetime(2026, 12, 28, 0, 5, tzinfo=UTC)

    def _synced(self, when: datetime) -> None:
        MergeHistorySync.objects.update(synced_at=when)
        MergeHistoryState.objects.update(reached_at=when)

    def test_a_new_week_waits_for_the_repositories(self, history):
        self._synced(self.MONDAY - timedelta(minutes=30))

        report = _report(self.MONDAY)

        assert report.periods.current.dates == "Sep 28 – Dec 20, 2026"
        assert (report.state, report.coverage.incomplete) == (ReportState.READY, 0)

    def test_a_new_week_counts_once_every_repository_is_fetched(self, history):
        self._synced(self.MONDAY)
        history.repository("g/loading", backfilled_at=None, synced_at=None)

        assert _report(self.MONDAY).periods.current.dates == "Oct 5 – Dec 27, 2026"

    def test_a_repository_still_behind_after_a_day_is_left_out(self, history):
        history.repository("g/behind", synced_at=self.MONDAY - timedelta(hours=2))
        tuesday = self.MONDAY + timedelta(days=1)
        MergeHistoryState.objects.update(reached_at=tuesday)

        report = _report(tuesday)

        assert report.periods.current.dates == "Oct 5 – Dec 27, 2026"
        assert (report.coverage.covered, report.coverage.incomplete) == (1, 1)

    def test_an_outage_stops_the_clock(self, history, admin_client):
        self._synced(self.MONDAY - timedelta(hours=3))
        history.merge(LAST_WEEK - timedelta(weeks=1))
        thursday = self.MONDAY + timedelta(days=3)

        report = _report(thursday)

        assert report.periods.current.dates == "Sep 28 – Dec 20, 2026"
        assert report.coverage.incomplete == 0
        text = _text(admin_client, thursday)
        assert "DAIV hasn’t fetched from GitLab since Dec 27, 2026, 21:05." in text
        assert "The figures stay on the last 12 weeks it has in full." in text

    def test_an_hour_without_an_answer_is_no_outage(self, history):
        MergeHistoryState.objects.update(reached_at=NOW - timedelta(hours=1))
        assert _report().periods.last_fetch is None

        MergeHistoryState.objects.update(reached_at=None)
        assert _report().periods.last_fetch is None

    def test_the_baseline_begins_at_the_first_full_week_known(self):
        history = History()
        history.reach_back_to(datetime(2026, 3, 2, tzinfo=UTC))
        assert _report().periods.baseline.count == 14

        history.reach_back_to(datetime(2026, 2, 24, tzinfo=UTC))
        assert _report().periods.baseline.count == 14

    @pytest.mark.parametrize(("days", "weeks"), [(1, 52), (7, 50)])
    def test_a_first_merge_in_the_first_week_fetched_gives_a_full_year(self, days, weeks):
        History().reach_back_to(YEAR_BEFORE + timedelta(days=days))

        periods = _report().periods

        assert (periods.baseline.count, periods.is_full_year) == (weeks, weeks == 52)

    def test_daiv_is_new_until_twelve_full_weeks_passed(self):
        for started, is_new in ((datetime(2026, 10, 5, tzinfo=UTC), True), (datetime(2026, 10, 4, tzinfo=UTC), False)):
            MergeHistoryState.objects.update_or_create(pk=1, defaults={"daiv_start": started})
            assert ImpactReport(NOW).periods.is_new is is_new
        monday_in_lisbon = datetime(2026, 10, 4, 23, tzinfo=UTC)
        MergeHistoryState.objects.update(daiv_start=monday_in_lisbon)
        assert not ImpactReport(NOW).periods.is_new


class TestTrend:
    def test_the_columns_add_up_and_end_with_the_period(self, history):
        for weeks in range(0, 80, 3):
            history.merge(LAST_WEEK - timedelta(weeks=weeks), times=2, daiv=weeks % 2 == 0)

        delivery = _report().delivery

        columns = delivery.trend.columns
        assert (len(columns), delivery.trend.weeks_per_column) == (21, 4)
        assert sum(column.delivery.merges for column in columns) == 54
        assert columns[0].dates == "Jun 9 – Jun 15, 2025"
        assert columns[0].delivery.weeks == 1
        assert sum(column.delivery.merges for column in columns[-3:]) == delivery.now.merges
        assert delivery.trend.current_from == pytest.approx(18 / 21 * 100, abs=0.01)

    def test_daivs_start_sits_on_its_date(self, history):
        history.merge(LAST_WEEK)
        history.merge(BEFORE)

        trend = _report().delivery.trend

        # The column of 11 May to 7 June ends where the week of the start begins, 2.5 days before the start.
        full_columns = 1 + (52 - 1) / 4
        assert trend.baseline_until == pytest.approx(full_columns / 21 * 100, abs=0.01)
        since_monday = (START - datetime(2026, 6, 7, 23, tzinfo=UTC)) / timedelta(weeks=4)
        assert trend.start_at == pytest.approx((full_columns + since_monday) / 21 * 100, abs=0.01)

    def test_a_long_trend_has_columns_of_twelve_weeks(self, admin_client):
        history = History(started=datetime(2024, 1, 10, 12, tzinfo=UTC))
        history.reach_back_to(datetime(2023, 1, 2, tzinfo=UTC))
        history.merge(datetime(2023, 6, 7, tzinfo=UTC))
        history.merge(LAST_WEEK)

        trend = _report().delivery.trend

        assert (trend.weeks_per_column, len(trend.columns)) == (12, 18)
        assert trend.columns[-1].dates == "Oct 5 – Dec 27, 2026"
        assert "One bar is 12 weeks" in _text(admin_client)

    def test_a_column_without_a_developer_stays_empty(self, history, admin_client):
        history.merge(BEFORE)
        history.merge(LAST_WEEK)

        columns = _block(open_impact(admin_client)).select(".impact-chart__col")

        assert [bool(column.select(".impact-chart__bar")) for column in columns].count(True) == 2
        assert len([column for column in columns if column.get("tabindex")]) == 2

    def test_the_hidden_table_holds_the_figures(self, history, admin_client):
        history.merge(BEFORE, times=3)
        history.merge(LAST_WEEK, times=1200)

        table = _block(open_impact(admin_client)).select_one(".impact-chart table")

        rows = [[cell.text for cell in row.find_all(["th", "td"])] for row in table.find_all("tr")]
        assert "DAIV’s start: Jun 10, 2026" in table.caption.text
        assert len(rows) == 1 + 21 + 2
        assert rows[-3] == ["Nov 30 – Dec 27, 2026", "1,200.0", "0.0", "1,200.0", "1,200", "0.3"]
        assert rows[-2] == ["Year before DAIV", "3.0", "0.0", "3.0", "3", "0.0"]


class TestOutcomes:
    def _finished(self, history, state: str, **fields):
        return history.merge(LAST_WEEK, history.bot, state=state, **({"merged_at": None} | fields))

    def test_the_counts_match_a_hand_count(self, history, admin_client):
        long_ago, recently = NOW - timedelta(days=31), NOW - timedelta(days=29)
        end = datetime(2026, 12, 28, tzinfo=UTC)
        history.merge(LAST_WEEK, history.bot, times=2)
        history.merge(LAST_WEEK, history.bot, target_branch="develop")
        edited = history.merge(LAST_WEEK, history.bot, target_branch="develop")
        commits_by(edited, [(history.ada, "ada", "", 1, 0)])
        for when in (datetime(2026, 10, 4, 12, tzinfo=UTC), end):
            history.merge(when, history.bot)
            self._finished(history, "closed", closed_at=when)
        history.merge(LAST_WEEK, times=3)
        self._finished(history, "closed", closed_at=LAST_WEEK, target_branch="develop")
        self._finished(history, "closed", closed_at=LAST_WEEK, author=history.ada)
        HistoryMergeRequest.objects.filter(state="open").delete()
        self._finished(history, "open", opened_at=long_ago)
        self._finished(history, "open", opened_at=recently)
        self._finished(history, "open", opened_at=long_ago, author=history.ada)

        assert _report().outcomes == Outcomes(as_written=3, after_commits=1, closed=1, still_open=1, unreadable=0)
        block = _block(open_impact(admin_client))
        text = _words(block)
        assert "4 of 5 finished were merged" in text
        assert (
            "Merged as DAIV wrote them 3 Merged after people added commits 1 Closed without merging 1"
            " Still open today after 30 days 1" in text
        )
        bar = block.select_one(".impact-outcome-bar")
        assert bar["aria-label"] == (
            "3 merged as DAIV wrote them, 1 merged after people added commits, 1 closed without merging"
        )
        assert [part["style"] for part in bar.find_all("span")] == ["flex: 3", "flex: 1", "flex: 1"]

    def test_whose_commits_they_are(self, history, admin_user):
        bo = author("Bo", mail("bo"))
        for by, commits, merge_commits in [(bo, 1, 1), (author("renovate", mail("r")), 2, 0), (bo, 3, 1)]:
            merged = history.merge(LAST_WEEK, history.bot, daiv=True)
            commits_by(merged, [(by, by.name, by.email, commits, merge_commits)])

        assert (_report().outcomes.as_written, _report().outcomes.after_commits) == (2, 1)

        bo.correct(automated=True, by=admin_user)

        assert (_report().outcomes.as_written, _report().outcomes.after_commits) == (3, 0)

    def test_unread_commits_leave_out_merged_ones_only(self, history):
        gave_up = {"authorship_sha": "", "authorship_failures": 5}
        HistoryMergeRequest.objects.filter(state="open").delete()
        self._finished(history, "merged", merged_at=LAST_WEEK, **gave_up)
        self._finished(history, "closed", closed_at=LAST_WEEK, **gave_up)
        self._finished(history, "open", opened_at=NOW - timedelta(days=31), **gave_up)

        report = _report()

        assert report.outcomes == Outcomes(as_written=0, after_commits=0, closed=1, still_open=1, unreadable=1)
        assert (report.cost.changes.total, report.coverage.unreadable) == (0, 1)

    def test_nothing_finished(self, history, admin_client):
        block = _block(open_impact(admin_client))

        text = _words(block)
        assert (
            "None of DAIV’s merge requests was merged or closed in these weeks. Still open today after 30 days 1"
            in text
        )
        assert not block.select(".impact-outcome-bar")

    def test_only_unread_ones_finished(self, history, admin_client):
        history.merge(LAST_WEEK, history.bot, authorship_sha="", authorship_failures=5)

        text = _text(admin_client)

        assert (
            "DAIV couldn’t read the commits of the merge requests merged in these weeks, so there is no outcome to"
            " show. Still open today after 30 days 1" in text
        )
        assert "None of DAIV’s merge requests" not in text

    def test_all_closed(self, history, admin_client):
        self._finished(history, "closed", closed_at=LAST_WEEK)

        block = _block(open_impact(admin_client))

        assert "0 of 1 finished were merged" in _words(block)
        assert len(block.select(".impact-outcome-bar span")) == 1

    @pytest.mark.parametrize("fields", [{"backfilled_at": None}, {"unreachable_since": NOW}])
    def test_a_repository_left_out_is_in_none_of_the_figures(self, history, fields):
        before = _report()
        left_out = history.repository("g/left-out", former_repo_ids=["g/was"], **fields)
        history.merge(LAST_WEEK, history.bot, repo=left_out, daiv=True)
        self._finished(history, "closed", closed_at=LAST_WEEK, repo=left_out)
        history.spend(LAST_WEEK, repo_id="g/left-out")
        history.spend(LAST_WEEK, repo_id="g/was")

        assert (_report().outcomes, _report().cost) == (before.outcomes, before.cost)


class TestPage:
    @pytest.fixture
    def compared(self, history):
        people = [history.person(f"1{number}", f"dev{number}") for number in range(6)]
        for weeks in range(12):
            for person in people:
                history.merge(LAST_WEEK - timedelta(weeks=weeks), person, times=2, daiv=weeks % 3 == 0)
        for weeks in range(1, 53):
            for person in people:
                history.merge(START - timedelta(weeks=weeks), person)
        return history

    def test_the_complete_state(self, compared, admin_client):
        response = open_impact(admin_client)

        text = _text(admin_client)
        assert "Oct 5 – Dec 27, 2026, 12 full weeks" in text
        assert "These figures cover the one repository it worked in." in text
        assert "1.0 → to 2.0 merge requests merged per active developer per week" in text
        assert "Latest 12 weeks: 144 merged, about 6.0 developers active a week." in text
        assert "Year before DAIV (Jun 9, 2025 – Jun 7, 2026): 312 merged, about 6.0 developers active a week." in text
        assert "One bar is 4 weeks" in text
        rows = [[cell.text for cell in row.find_all("td")] for row in _block(response).select(".impact-split tbody tr")]
        assert rows == [["0.0", "0.7", "+0.7"], ["1.0", "1.3", "+0.3"]]
        assert SINCE in text
        assert "caveat-note" not in str(_block(response))
        page = BeautifulSoup(response.content, "html.parser")
        assert page.select_one(".page-lede").text == (
            "What DAIV’s work came to, what it cost and what changed since it started."
        )
        assert not page.find("nav", attrs={"aria-label": "Period"})
        assert "hx-get" not in _block(response).attrs

    def test_the_three_measures_share_the_block(self, compared, admin_client):
        block = _block(open_impact(admin_client))

        assert [heading.text for heading in block.find_all("h3")] == [
            "Has delivery changed since DAIV?",
            "What became of DAIV’s merge requests?",
            "What did a merged change cost?",
        ]
        text = _words(block)
        assert text.endswith(
            "The cost is model spend only, without servers or people’s time. “As DAIV wrote them” means that no person"
            " added commits, not that the first attempt was accepted."
        )
        assert not re.search(r"%|because of it\w", text)

    def test_a_fall_looks_like_a_rise(self, history, admin_client):
        def classes() -> set[str]:
            block = _block(open_impact(admin_client))
            return {name for tag in block.find_all(class_=True) for name in tag["class"]}

        history.merge(BEFORE, times=2)
        history.merge(LAST_WEEK, times=5, daiv=True)
        rose = classes()
        history.merge(BEFORE, times=20)

        assert classes() - {"chart-card--left", "chart-card--right"} == rose - {"chart-card--left", "chart-card--right"}
        assert "\u221222.0" in _text(admin_client)

    def test_what_is_left_out(self, compared, admin_client):
        for number in range(4):
            compared.person(f"5{number}", f"tool{number}", is_platform_bot=True)
        RepositoryCatalog.objects.bulk_create(
            RepositoryCatalog(provider=provider, slug=slug, synced_at=NOW)
            for provider, slug in [("gitlab", "g/a"), ("github", "o/x"), *(("gitlab", f"g/n{n}") for n in range(9))]
        )

        block = _block(open_impact(admin_client))

        text = _words(block)
        assert (
            "Delivery counts merges into default branches only, and leaves out 4 automated accounts and"
            " 9 repositories DAIV never worked in." in text
        )
        link = block.find("a", string="4 automated accounts")
        assert link["href"] == reverse("insights_impact_accounts")

    def test_nothing_left_out(self, compared, admin_client):
        assert "leaves out no automated accounts and no repositories." in _text(admin_client)

    def test_a_tracked_repository_daiv_did_nothing_in_was_never_worked_in(self, compared):
        idle = compared.repository("g/idle", worked_in=False)
        committed = compared.repository("g/committed", worked_in=False, former_repo_ids=["g/was"])
        DaivCommit.objects.create(
            merge_request=compared.merge(LAST_WEEK, repo=committed), sha="c1", authored_at=LAST_WEEK
        )
        for slug in ("g/a", idle.repo_id, "g/was"):
            RepositoryCatalog.objects.create(provider="gitlab", slug=slug, synced_at=NOW)

        coverage = _report().coverage

        assert (coverage.covered, coverage.never_worked_in) == (2, 1)

    def test_commits_that_cannot_be_read_are_said(self, compared, admin_client):
        gave_up = {"authorship_sha": "", "authorship_failures": 5}
        compared.merge(LAST_WEEK, target_branch="release", **gave_up)
        said = (
            "DAIV couldn’t read the commits of {} merged in these weeks: delivery counts {} as without DAIV’s code, and"
        )
        said += " the outcome and the merged changes leave {} out."
        assert said.format("1 merge request", "it", "it") in _text(admin_client)

        for when in (LAST_WEEK, LAST_WEEK, BEFORE):
            compared.merge(when, **gave_up)
        compared.merge(LAST_WEEK, compared.person("50", "tool", is_platform_bot=True), **gave_up)
        compared.merge(LAST_WEEK, repo=compared.repository("g/gone", unreachable_since=NOW), **gave_up)
        compared.merge(LAST_WEEK, authorship_sha="", updated_at=BEFORE)

        assert said.format("3 merge requests", "them", "them") in _text(admin_client)

    @pytest.mark.parametrize(
        ("times", "said"), [(1, "1 merge request merged|it out"), (2, "2 merge requests merged|them out")]
    )
    def test_unread_commits_without_a_delivery_figure(self, admin_client, times, said):
        history = History(started=datetime(2026, 11, 18, 12, tzinfo=UTC))
        history.reach_back_to(YEAR_BEFORE)
        history.merge(LAST_WEEK, times=times, authorship_sha="", authorship_failures=5, updated_at=LAST_WEEK)
        merged, left_out = said.split("|")

        assert (
            f"DAIV couldn’t read the commits of {merged} in these weeks: the outcome and the merged changes leave"
            f" {left_out}." in _text(admin_client)
        )

    def test_a_short_baseline_is_named_by_its_length(self, admin_client):
        history = History()
        history.reach_back_to(datetime(2025, 12, 24, tzinfo=UTC))
        history.merge(BEFORE)
        history.merge(LAST_WEEK)

        text = _text(admin_client)

        assert "23 weeks before DAIV (Dec 29, 2025 – Jun 7, 2026): 1 merged" in text
        assert "Only 23 weeks of history exist before DAIV’s start, so the comparison uses those" in text
        assert "Year before" not in text
        assert SINCE in text

    def test_daiv_is_new(self, admin_client):
        history = History(started=datetime(2026, 11, 18, 12, tzinfo=UTC))
        history.reach_back_to(YEAR_BEFORE)
        history.merge(LAST_WEEK, history.bot, daiv=True)
        history.spend(LAST_WEEK, "4.60")

        text = _text(admin_client)

        assert "1 of 1 finished was merged" in text
        assert "$4.60 of model spend per merged change" in text
        assert "Each change counts once here" not in text
        assert "DAIV started on Nov 18, 2026 and has 5 full weeks so far." in text
        assert "The comparison shows from Feb 15, 2027." in text
        assert "Delivery will count merges into default branches only, and leave out" in text
        assert "per active developer" not in text
        assert SINCE not in text

    def test_daiv_is_new_without_a_history(self, admin_client):
        history = History(started=datetime(2026, 11, 18, 12, tzinfo=UTC))
        history.reach_back_to(datetime(2026, 10, 11, 12, tzinfo=UTC))

        text = _text(admin_client)

        assert "Only 5 full weeks of history exist before DAIV’s start on Nov 18, 2026, and a fair comparison" in text
        assert "The comparison shows" not in text

    @pytest.mark.parametrize(
        ("first", "said"),
        [
            (datetime(2026, 5, 3, 12, tzinfo=UTC), "Only 5 full weeks of history exist before DAIV’s start"),
            (datetime(2026, 5, 31, 12, tzinfo=UTC), "Only 1 full week of history exists before DAIV’s start"),
            (datetime(2026, 6, 9, tzinfo=UTC), "No full week of history exists before DAIV’s start"),
        ],
    )
    def test_too_little_history(self, admin_client, first, said):
        history = History()
        history.reach_back_to(first)
        history.merge(LAST_WEEK, times=3)

        text = _text(admin_client)

        assert f"No comparison. {said}, and a fair one needs 12." in text
        assert "3.0 merge requests merged per active developer per week" in text
        assert "Behind it: 3 merged" in text
        assert "Year before" not in text
        assert len(_block(open_impact(admin_client)).select(".impact-chart__average")) == 1
        assert SINCE in text

    def test_nobody_active_before(self, history, admin_client):
        history.merge(LAST_WEEK)

        text = _text(admin_client)

        assert "No comparison. No developer was active in the weeks before DAIV’s start." in text
        assert SINCE in text

    def test_nobody_active_now(self, history, admin_client):
        history.merge(BEFORE)

        block = _block(open_impact(admin_client))

        assert "No delivery figure No developer was active in these weeks." in _words(block)
        assert not block.select(".impact-chart, .impact-split")
        assert SINCE not in block.text

    def test_few_developers(self, compared, admin_client):
        note = "With fewer than 5 developers active a week"
        assert note not in _text(admin_client)

        PlatformAccount.objects.filter(username__in=["dev0", "dev1"]).update(automated_override=True)

        assert note in _text(admin_client)

    def test_daiv_has_not_started(self, admin_client):
        MergeHistoryState.objects.update_or_create(pk=1, defaults={"ever_listed": True})

        text = _text(admin_client)

        assert text == (
            "DAIV hasn’t opened a merge request yet Impact shows what became of DAIV’s merge requests,"
            " what they cost and whether delivery changed. It starts with the first one."
        )

    def test_daiv_has_not_listed_yet(self, admin_client):
        block = _block(open_impact(admin_client))

        assert "DAIV is fetching the merge history" in block.text
        assert "repositories complete" not in block.text
        assert block["hx-trigger"] == "every 60s"

    def test_the_first_fetch_updates_by_itself(self, admin_client):
        history = History()
        MergeHistorySync.objects.update(backfilled_at=None, synced_at=None)
        history.repository("g/b", backfilled_at=None)
        history.repository("g/gone", unreachable_since=NOW)
        MergeHistoryState.objects.update(reached_at=NOW - timedelta(hours=2))

        block = _block(open_impact(admin_client))

        text = _words(block)
        assert "0 of 2 repositories complete" in text
        assert "DAIV hasn’t fetched from GitLab since Dec 30, 2026, 10:00." in text
        assert "The figures stay" not in text
        assert (block["hx-get"], block["hx-select"], block["hx-trigger"]) == (URL, "#impact", "every 60s")

    def test_incomplete_and_unreachable_repositories(self, compared, admin_client):
        for number in range(2):
            compared.repository(f"g/loading{number}", backfilled_at=None)
        missing = compared.repository("g/missing")
        compared.merge(LAST_WEEK, repo=missing, authorship_sha="")
        for number in range(2):
            gone = compared.repository(f"g/gone{number}", unreachable_since=NOW)
            compared.merge(LAST_WEEK, repo=gone)

        text = _text(admin_client)

        assert "These figures cover 1 of the 6 repositories it worked in." in text
        assert (
            "The history of 3 repositories is still being fetched."
            " They are left out of all three measures until it is complete." in text
        )
        assert (
            "DAIV can no longer reach 2 of the 6 repositories it worked in,"
            " so they are left out of all three measures." in text
        )
        assert "Latest 12 weeks: 144 merged" in text

    def test_no_repository_can_be_reached(self, admin_client):
        History()
        MergeHistorySync.objects.update(unreachable_since=NOW)

        text = _text(admin_client)

        assert "DAIV can no longer reach any repository it worked in" in text
        assert "per active developer" not in text

    def test_github_has_the_same_figures_and_says_pull_requests(self, admin_client):
        def seed(provider: str) -> History:
            history = History(provider)
            history.reach_back_to(YEAR_BEFORE)
            history.merge(BEFORE, times=2)
            history.merge(LAST_WEEK, times=3, daiv=True)
            history.merge(LAST_WEEK, history.bot, authorship_sha="", authorship_failures=5)
            history.merge(LAST_WEEK, history.bot, daiv=True, target_branch="develop")
            history.merge(LAST_WEEK, history.bot, state="closed", merged_at=None, closed_at=LAST_WEEK)
            return history

        seed("gitlab").spend(LAST_WEEK, "12", edited_files=None, code_changes=True, unpriced=5)
        gitlab = _text(admin_client)
        seed("github")
        with patch.object(codebase_settings, "CLIENT", GitPlatform.GITHUB):
            github = _text(admin_client)
            finished = HistoryMergeRequest.objects.filter(author__provider="github", author__is_bot_user=True)
            finished.filter(authorship_failures=0).exclude(state="open").delete()
            only_unread = _text(admin_client)
            finished.exclude(state="open").delete()
            nothing_finished = _text(admin_client)
            MergeHistoryState.objects.update(daiv_start=None)
            not_started = _text(admin_client)
            MergeHistoryState.objects.update(ever_listed=False)
            not_listed = _text(admin_client)

        assert github == gitlab.replace("merge request", "pull request")
        assert "1 of 2 finished was merged" in github
        assert "At least $3.00 of model spend per merged change" in github
        assert "merge request" not in not_started + not_listed + nothing_finished + only_unread

    def test_nobody_is_named(self, compared, admin_client, member_user):
        merged = compared.merge(LAST_WEEK, compared.bot)
        _published(member_user, compared, merged.iid)
        compared.spend(LAST_WEEK, "3", unpriced=5)
        dev = PlatformAccount.objects.get(username="dev1")
        commits_by(merged, [(dev, "Zz Committer", mail("zz-committer"), 1, 0)])
        PlatformAccount.objects.filter(username="ada").update(username="zz-ada", uid="987654321", name="Zz Ada")

        html = str(_block(open_impact(admin_client)))
        report = _report()
        result = repr((report.state, report.periods, report.coverage, report.delivery, report.outcomes, report.cost))

        names = [
            "Zz Committer",
            "zz-committer",
            "dev0",
            "daiv-bot",
            "zz-ada",
            "Zz Ada",
            "987654321",
            member_user.username,
            "g/a",
        ]
        assert not [name for name in names if name in html or name in result]

    @pytest.mark.parametrize("part", ["dashboard.impact.ImpactReport._merges", "dashboard.impact.PeriodSpend"])
    def test_a_failure_is_logged_and_said(self, compared, admin_client, caplog, part):
        with (
            caplog.at_level(logging.ERROR, logger="daiv.dashboard"),
            patch(part, side_effect=RuntimeError("secret-internals")),
        ):
            response = open_impact(admin_client)

        block = _block(response)
        assert "Couldn’t work out these figures" in block.text
        assert "secret-internals" not in response.content.decode()
        (record,) = [record for record in caplog.records if record.name == "daiv.dashboard"]
        assert (record.levelno, record.exc_info[0]) == (logging.ERROR, RuntimeError)


class TestAccess:
    def _tabs(self, response) -> dict[str, str]:
        tabs = BeautifulSoup(response.content, "html.parser").find("nav", attrs={"aria-label": "Insights"})
        return {tab.get_text(strip=True): tab["href"] for tab in tabs.find_all("a")}

    def test_a_member_has_no_tab_and_no_page(self, member_client, client):
        assert member_client.get(URL).status_code == 403
        assert list(self._tabs(member_client.get(reverse("insights")))) == ["Activity", "Spend"]
        assert client.get(URL).status_code == 302

    def test_the_filters_pass_through_impact(self, admin_client):
        query = "?period=30d&scope=mine"

        tabs = self._tabs(admin_client.get(reverse("insights_spend") + query))
        assert tabs["Impact"] == URL + query

        response = admin_client.get(tabs["Impact"])
        assert self._tabs(response) == {
            "Activity": reverse("insights") + query,
            "Spend": reverse("insights_spend") + query,
            "Impact": URL + query,
        }

    def test_the_sidebar_shows_insights(self, admin_client):
        assert admin_client.get(URL).context["nav_active_section"] == "insights"


def test_the_change_is_signed():
    assert [Delivery._signed(Decimal(value)) for value in ("0.6", "-0.6", "-0.0", "0.0")] == [
        "+0.6",
        "\u22120.6",
        "0.0",
        "0.0",
    ]
