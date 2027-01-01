"""The cost of a merged change on the Impact view: which spend and which merges it counts, and what the page says."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

from django.utils import translation

import pytest
from bs4 import BeautifulSoup
from dashboard.impact import ImpactReport
from dashboard.impact_cost import Amount, Bound, Cost, CostState, MergedChanges, SpendSum
from dashboard.insights import Window
from dashboard.spend import SpendReport

from codebase.models import HistoryMergeRequest
from tests.unit_tests.dashboard.factories import NOW, START, History, open_impact, spend_record
from tests.unit_tests.plugins.helpers import text as _words

pytestmark = pytest.mark.django_db

WEEK_8 = datetime(2026, 11, 24, 12, tzinfo=UTC)
WEEK_9 = WEEK_8 + timedelta(weeks=1)
BEFORE = datetime(2026, 9, 2, 12, tzinfo=UTC)
OTHER_SPEND = "Other model spend: reviews, questions, schedules and the rest"
ATTEMPTS = "DAIV has recorded failed attempts at code since Nov 30, 2026. Some earlier ones count as other spend"
GAP_ENDS = "This gap ends on Feb 22, 2027."
REASON = ", so the real cost can be higher. "


@pytest.fixture
def history():
    history = History()
    history.reach_back_to(datetime(2025, 6, 4, 12, tzinfo=UTC))
    return history


def _cost() -> Cost:
    return ImpactReport(NOW).load().cost


def _side(client, now: datetime = NOW) -> str:
    """The words of the cost's part of the block."""
    return _words(BeautifulSoup(open_impact(client, now).content, "html.parser").select_one(".impact-side__cost"))


class TestSpend:
    @pytest.mark.parametrize(
        ("run", "is_code"),
        [
            pytest.param({"edited_files": True}, True, id="a failed run that edited a file"),
            pytest.param({"edited_files": False}, False, id="a review that wrote a report"),
            pytest.param({"edited_files": None}, False, id="a run without a record of edits"),
            pytest.param({"edited_files": False, "publish_status": "opened"}, True, id="a run that published"),
            pytest.param({"edited_files": None, "publish_status": "failed"}, True, id="a run that failed to publish"),
            pytest.param({"edited_files": False, "code_changes": True}, True, id="a run that changed code"),
            pytest.param(
                {"edited_files": False, "repo_publishes": [{"repository": "g/b"}]}, True, id="another repository's code"
            ),
            pytest.param({"edited_files": True, "task": "memory_extraction"}, False, id="a memory call of a code run"),
        ],
    )
    @pytest.mark.parametrize("repo_id", ["g/a", "g/never-worked-in"])
    def test_what_worked_on_code(self, history, run, is_code, repo_id):
        history.spend(WEEK_8, "2", repo_id=repo_id, **run)

        cost = _cost()

        assert (cost.code.cost, cost.other.cost) == ((2, 0) if is_code else (0, 2))

    def test_a_deleted_run_is_other_spend(self, history):
        history.spend(WEEK_8, "2").run.delete()

        assert (_cost().code.records, _cost().other.cost) == (0, 2)

    def test_the_two_add_up_to_the_total_on_spend(self, history, admin_user):
        history.spend(WEEK_8, "2.5")
        history.spend(WEEK_8, "1.25", repo_id="g/tried")
        history.spend(WEEK_9, "0.333333", edited_files=False)
        history.spend(WEEK_9, "0.1", task="title")
        spend_record(occurred_at=WEEK_9, cost="0.7", task="memory_consolidation")
        for outside in (datetime(2026, 10, 4, 12, tzinfo=UTC), datetime(2026, 12, 28, tzinfo=UTC)):
            history.spend(outside, "100")

        report = ImpactReport(NOW)
        window = Window(date(2026, 10, 5), date(2026, 12, 27))

        assert report.cost.code.cost == Decimal("3.75")
        assert (
            report.cost.code.cost + report.cost.other.cost
            == (SpendReport(admin_user, window, None, "all").totals()["cost"])
        )

    def test_a_former_path_is_the_repositorys(self, history):
        history.repository("g/gone", former_repo_ids=["g/a"], unreachable_since=NOW)
        history.spend(WEEK_8, "2", repo_id="g/a")

        assert _cost().code.cost == 2


class TestMergedChanges:
    def _merge(self, history, when, *shas, **fields) -> HistoryMergeRequest:
        row = history.merge(when, **fields)
        for sha in shas:
            history.commit(row, sha, START + timedelta(hours=sum(sha.encode())))
        return row

    @pytest.mark.parametrize("how", ["merge", "squash", "squash into the merge commit", "rebase"])
    @pytest.mark.parametrize(("first", "changes"), [(WEEK_8, 1), (BEFORE, 0)])
    def test_a_release_brings_in_nothing_new(self, history, how, first, changes):
        row = self._merge(history, first, "c1", by=history.bot, target_branch="develop")
        release = history.merge(first + timedelta(weeks=1) if changes else WEEK_9)
        if how == "merge":
            history.commit(release, "c1", START)
        elif how == "rebase":
            history.commit(release, "rebased", row.daiv_commits.get().authored_at)
        else:
            field = "squash_commit_sha" if how == "squash" else "merge_commit_sha"
            HistoryMergeRequest.objects.filter(pk=row.pk).update(**{field: "squashed"})
            history.commit(release, "squashed", first)

        cost = _cost()

        assert cost.changes == MergedChanges(by_daiv=changes, by_people=0)
        assert (cost.merges_in_delivery, cost.explains_delivery_count) == (1, changes == 0)

    def test_a_release_with_something_new_is_a_change(self, history):
        self._merge(history, WEEK_8, "c1", by=history.bot, target_branch="develop")
        self._merge(history, WEEK_9, "c1", "c2")

        assert _cost().changes == MergedChanges(by_daiv=1, by_people=1)

    def test_two_merges_at_once_go_by_number(self, history):
        self._merge(history, WEEK_8, "c1", by=history.bot, target_branch="develop")
        self._merge(history, WEEK_8, "c1")

        assert _cost().changes == MergedChanges(by_daiv=1, by_people=0)

    def test_two_commits_of_one_merge_do_not_hide_each_other(self, history):
        row = history.merge(WEEK_8, squash_commit_sha="c1")
        history.commit(row, "c1")
        history.commit(row, "c2")

        assert _cost().changes.total == 1

    def test_another_repository_hides_nothing(self, history):
        self._merge(history, WEEK_8, "c1")
        self._merge(history, WEEK_9, "c1", repo=history.repository("g/fork"))

        assert _cost().changes.total == 2

    def test_an_unread_merge_is_no_change_but_comes_before(self, history):
        self._merge(history, WEEK_8, "c1", authorship_sha="older", authorship_failures=5, merge_commit_sha="made")
        self._merge(history, WEEK_9, "c1")
        self._merge(history, WEEK_9, "made")

        assert _cost().changes.total == 0

    def test_an_automated_accounts_change_is_opened_by_people(self, history):
        self._merge(history, WEEK_8, "c1", by=history.person("50", "tool", is_platform_bot=True))
        self._merge(history, WEEK_8, "c2", author=None)

        assert _cost().changes == MergedChanges(by_daiv=0, by_people=2)


class TestAttempts:
    def test_the_first_full_week_follows_the_last_run_without_a_record(self, history):
        history.spend(WEEK_8, edited_files=None)
        history.spend(WEEK_8 - timedelta(weeks=1), edited_files=None)
        history.spend(WEEK_9)

        cost = _cost()

        assert [str(day) for day in (cost.attempts_recorded_from, cost.attempts_complete_from)] == [
            "2026-11-30",
            "2027-02-22",
        ]

    def test_a_run_after_the_period_moves_the_date(self, history):
        history.spend(WEEK_8, edited_files=None)
        history.spend(NOW, edited_files=None, repo_id="g/elsewhere")

        assert str(_cost().attempts_recorded_from) == "2027-01-04"

    def test_only_runs_with_spend_of_their_own_in_the_period_count(self, history):
        history.spend(BEFORE, edited_files=None)
        history.spend(WEEK_8, edited_files=None, task="title")
        spend_record(occurred_at=WEEK_8, task="title")
        history.spend(NOW, edited_files=None)

        assert not _cost().attempts_incomplete


class TestPage:
    def _changes(self, history, by_daiv: int, by_people: int = 0, **fields) -> None:
        for person, times in ((history.bot, by_daiv), (history.ada, by_people)):
            if times:
                history.merge(WEEK_8, person, times=times, daiv=True, **fields)

    def test_the_cost_per_change(self, history, admin_client):
        self._changes(history, 2, 1)
        history.spend(WEEK_8, "13.80")
        history.spend(WEEK_8, "9.995", edited_files=False)

        assert _side(admin_client) == (
            "What did a merged change cost? $4.60 of model spend per merged change"
            " $14 on code, failed attempts included, over 3 merged changes with DAIV’s code: 2 opened by DAIV and 1 by"
            f" people. {OTHER_SPEND} $10"
        )

    @pytest.mark.parametrize(
        ("by_daiv", "by_people", "said"),
        [
            (1, 0, "over 1 merged change with DAIV’s code, opened by DAIV."),
            (0, 1, "over 1 merged change with DAIV’s code, opened by people."),
            (2, 0, "over 2 merged changes with DAIV’s code, all opened by DAIV."),
            (0, 2, "over 2 merged changes with DAIV’s code, all opened by people."),
        ],
    )
    def test_one_side_opened_them_all(self, history, admin_client, by_daiv, by_people, said):
        self._changes(history, by_daiv, by_people)
        history.spend(WEEK_8)

        assert said in _side(admin_client)

    def test_some_models_without_a_price(self, history, admin_client):
        self._changes(history, 2)
        history.spend(WEEK_8, "9.20")
        history.spend(WEEK_8, "1", model="local-b", unpriced=5)
        history.spend(WEEK_8, "31", edited_files=False)
        one = _side(admin_client)
        history.spend(WEEK_8, "0", edited_files=False, model="local-a", unpriced=110)

        assert "At least $5.10 of model spend per merged change At least $10 on code" in one
        assert f"{OTHER_SPEND} at least $31 One model has no price, so the real cost is higher: local-b." in one
        assert "Some models have no price, so the real cost is higher: local-a, local-b." in _side(admin_client)

    def test_no_model_has_a_price(self, history, admin_client):
        self._changes(history, 2, target_branch="develop")
        history.spend(WEEK_8, "0", model="local-b", unpriced=110)
        history.spend(WEEK_8, "0", model="local-a", unpriced=110, edited_files=None)

        assert _side(admin_client) == (
            "What did a merged change cost? No cost to show None of the models used in these weeks has a price:"
            " local-a, local-b."
        )

    def test_no_model_that_worked_on_code_has_a_price(self, history, admin_client):
        history.merge(WEEK_8)
        self._changes(history, 2, target_branch="develop")
        history.spend(WEEK_8, "0", model="local-b", unpriced=110)
        history.spend(WEEK_8, "31", edited_files=False)
        cost = _cost()
        assert (cost.merges_in_delivery, cost.changes.total, cost.explains_delivery_count) == (0, 2, False)
        box = (
            "What did a merged change cost? No cost to show None of the models that worked on code in these weeks has a"
            f" price: local-b. {OTHER_SPEND}"
        )
        assert _side(admin_client) == f"{box} $31"

        history.spend(WEEK_8, "0", model="local-a", unpriced=110, edited_files=False)
        price_note = "One model has no price, so the real cost is higher: local-a."
        assert _side(admin_client) == f"{box} at least $31 {price_note}"

        history.spend(WEEK_8, "1", edited_files=None)
        assert _side(admin_client) == f"{box} $32 {ATTEMPTS}. {GAP_ENDS} {price_note}"

    def test_a_free_model_has_a_price(self, history, admin_client):
        self._changes(history, 1)
        history.spend(WEEK_8, "0", model="free")
        history.spend(WEEK_8, "0", model="local", unpriced=110)

        assert "At least $0 of model spend per merged change At least $0 on code" in _side(admin_client)

    def test_before_the_upgrade(self, history, admin_client):
        self._changes(history, 2)
        history.spend(WEEK_8, "20")
        history.spend(WEEK_8, "31", edited_files=None)

        text = _side(admin_client)

        assert "At least $10.00 of model spend per merged change At least $20 on code" in text
        assert text.endswith(f"{OTHER_SPEND} up to $31 {ATTEMPTS}{REASON}{GAP_ENDS}")

    @pytest.mark.parametrize(
        ("now", "said"),
        [
            (datetime(2027, 1, 3, 12, tzinfo=UTC), "DAIV records all failed attempts at code from Jan 4, 2027."),
            (datetime(2027, 1, 4, 12, tzinfo=UTC), "DAIV has recorded failed attempts at code since Jan 4, 2027."),
        ],
    )
    def test_in_the_week_of_the_upgrade(self, history, admin_client, now, said):
        history.spend(WEEK_8, edited_files=None)
        history.spend(NOW, edited_files=None)

        assert f"{said} Some earlier ones count as other spend. This gap ends on Mar 29, 2027." in _side(
            admin_client, now
        )

    def test_before_the_upgrade_and_a_model_without_a_price(self, history, admin_client):
        self._changes(history, 2)
        history.spend(WEEK_8, "20", unpriced=5)
        history.spend(WEEK_8, "31", edited_files=None)

        text = _side(admin_client)

        assert "At least $10.00 of model spend per merged change At least $20 on code" in text
        assert text.endswith(
            f"{OTHER_SPEND} $31 {ATTEMPTS}{REASON}{GAP_ENDS}"
            " One model has no price, so the real cost is higher: priced."
        )

    def test_nothing_merged(self, history, admin_client):
        history.spend(WEEK_8, "74")
        history.spend(WEEK_8, "31", edited_files=False)

        assert _side(admin_client) == (
            "What did a merged change cost? $74 of model spend on code, and no merged change There is no cost per"
            f" merged change until one is merged. {OTHER_SPEND} $31"
        )

        history.spend(WEEK_8, "0", edited_files=None)

        text = _side(admin_client)
        assert "At least $74 of model spend on code" in text
        assert text.endswith(f"up to $31 {ATTEMPTS}{REASON}{GAP_ENDS}")

    @pytest.mark.parametrize(
        ("by_daiv", "by_people", "said"),
        [
            (8, 4, "12 changes with DAIV’s code were merged in these weeks: 8 opened by DAIV and 4 by people."),
            (1, 0, "1 change with DAIV’s code was merged in these weeks, opened by DAIV."),
            (0, 1, "1 change with DAIV’s code was merged in these weeks, opened by people."),
            (2, 0, "2 changes with DAIV’s code were merged in these weeks, all opened by DAIV."),
            (0, 2, "2 changes with DAIV’s code were merged in these weeks, all opened by people."),
        ],
    )
    def test_merged_without_spend(self, history, admin_client, by_daiv, by_people, said):
        self._changes(history, by_daiv, by_people)
        history.spend(WEEK_8, "18", edited_files=None)

        assert _side(admin_client) == (
            f"What did a merged change cost? No cost per merged change {said} There was no model spend on code in the"
            f" same weeks. {OTHER_SPEND} up to $18 {ATTEMPTS}. {GAP_ENDS}"
        )

    def test_neither(self, history, admin_client):
        assert _side(admin_client) == (
            f"What did a merged change cost? No cost to show DAIV didn’t work on code in these weeks. {OTHER_SPEND} $0"
        )

    @pytest.mark.parametrize(
        ("into_main", "said"), [(0, "none of them holds"), (1, "1 of them holds"), (2, "2 of them hold")]
    )
    @pytest.mark.parametrize("cost", ["12", None])
    def test_two_counts_are_explained(self, history, admin_client, into_main, said, cost):
        history.merge(WEEK_8)
        self._changes(history, into_main)
        self._changes(history, 1, target_branch="develop")
        if cost:
            history.spend(WEEK_8, cost)

        assert (
            "Each change counts once here, on any branch. Delivery counts merges into default branches instead:"
            f" {said} DAIV’s code. {OTHER_SPEND}" in _side(admin_client)
        )

    def test_equal_counts_need_no_explanation(self, history, admin_client):
        self._changes(history, 1)

        assert "Each change counts once" not in _side(admin_client)


@pytest.mark.parametrize(
    ("dollars", "bound", "is_rate", "shown"),
    [
        ("0", Bound.NONE, False, "$0"),
        ("0", Bound.NONE, True, "$0"),
        ("0", Bound.AT_LEAST, False, "at least $0"),
        ("0.009999", Bound.NONE, True, "under $0.01"),
        ("0.004", Bound.AT_LEAST, False, "at least $0"),
        ("0.004", Bound.UP_TO, False, "up to $0.01"),
        ("0.01", Bound.NONE, False, "$0.01"),
        ("9.994", Bound.NONE, False, "$9.99"),
        ("9.995", Bound.NONE, False, "$10"),
        ("14.50", Bound.AT_LEAST, False, "at least $14"),
        ("9.996", Bound.AT_LEAST, False, "at least $9.99"),
        ("5.109", Bound.AT_LEAST, True, "at least $5.10"),
        ("14.01", Bound.UP_TO, False, "up to $15"),
        ("9.991", Bound.UP_TO, False, "up to $10"),
        ("1234.565", Bound.NONE, True, "$1,234.57"),
        ("1234.5", Bound.NONE, False, "$1,235"),
    ],
)
def test_how_an_amount_is_written(dollars, bound, is_rate, shown):
    assert str(Amount(Decimal(dollars), bound, is_rate)) == shown


def test_an_amount_follows_the_readers_language():
    with translation.override("pt"):
        assert Amount(Decimal("4.6")).figure == "$4,60"


def test_a_model_without_tokens_leaves_the_sum_priced():
    assert not SpendSum(records=1).has_no_price
    assert Cost(SpendSum(records=1), SpendSum(), MergedChanges(by_daiv=1)).state == CostState.NO_SPEND
