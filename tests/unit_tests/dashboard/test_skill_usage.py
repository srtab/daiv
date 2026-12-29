import uuid
from datetime import datetime, time, timedelta

from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

import pytest
from bs4 import BeautifulSoup
from dashboard.skill_usage import SkillUsage
from sessions.models import Run, RunStatus, Session, SessionOrigin
from skills.models import SkillInvocation

from accounts.models import User
from tests.unit_tests.conftest import choose_language, write_skill
from tests.unit_tests.plugins.helpers import text as _words

pytestmark = pytest.mark.django_db

USAGE_URL = reverse("skills:usage", kwargs={"name": "code-review"})


@pytest.fixture(autouse=True)
def _code_review(skill_roots):
    write_skill(skill_roots[0], "code-review", "Reviews a change")


def _run(user=None, trigger=SessionOrigin.CHAT, *, session=None, title="Review it", status=RunStatus.SUCCESSFUL) -> Run:
    session = session or Session.objects.create(thread_id=str(uuid.uuid4()), origin=trigger, repo_id="daiv/api")
    return Run.objects.create(
        session=session, user=user, trigger_type=trigger, repo_id="daiv/api", title=title, status=status
    )


def _use(run=None, *, days_ago=0, at=time(0), repo="daiv/api", skill=None, run_id=None) -> SkillInvocation:
    use = SkillInvocation.objects.create(
        name=skill.name if skill else "code-review",
        source=("personal" if skill.user_id else "global") if skill else "builtin",
        skill=skill,
        repo_slug=repo,
        thread_id=uuid.uuid4(),
        run_id=run.pk if run else run_id,
    )
    day = timezone.localdate() - timedelta(days=days_ago)
    SkillInvocation.objects.filter(pk=use.pk).update(created=timezone.make_aware(datetime.combine(day, at)))
    return use


def _usage(period="30d", *, shows_people=True) -> SkillUsage:
    return SkillUsage(SkillInvocation.objects.all(), period, shows_people=shows_people)


def _tiles(usage) -> dict[str, tuple[int, str]]:
    return {tile.label: (tile.count, tile.change) for tile in usage.tiles}


def _ranked(usage) -> dict[str, dict[str, int]]:
    return {ranked.title: {row.label: row.count for row in ranked.rows} for ranked in usage.lists}


def _page(client, url=USAGE_URL) -> BeautifulSoup:
    response = client.get(url)
    assert response.status_code == 200
    return BeautifulSoup(response.content, "html.parser")


class TestPeriod:
    @pytest.mark.parametrize(
        ("query", "days"), [("", 30), ("7d", 7), ("30d", 30), ("90d", 90), ("today", 30), ("all", 30), ("x", 30)]
    )
    def test_comes_from_the_address(self, admin_client, query, days):
        _use()

        response = admin_client.get(USAGE_URL, {"period": query} if query else {})

        assert response.context["usage"].days == days
        nav = BeautifulSoup(response.content, "html.parser").select_one("nav[aria-label=Period]")
        assert [_words(link) for link in nav.select("a")] == ["7 days", "30 days", "90 days"]
        assert _words(nav.select_one("[aria-current]")) == f"{days} days"

    def test_and_the_one_before_are_whole_days_with_none_between(self):
        for days_ago in (0, 6, 7, 13, 14):
            _use(days_ago=days_ago, at=time(0))
            _use(days_ago=days_ago, at=time(23, 59, 59))

        usage = _usage("7d")

        assert _tiles(usage)["uses"] == (4, "same as the 7 days before")
        assert usage.total == 10


class TestTotals:
    def test_compare_with_the_days_before(self, member_user, admin_user):
        for _ in range(10):
            _use(_run(member_user), repo="daiv/web")
        for repo in ("a/one", "a/two", "a/two", "a/two"):
            _use(_run(member_user), days_ago=30, repo=repo)

        assert _tiles(_usage()) == {
            "uses": (10, "up from 4 in the 30 days before"),
            "person": (1, "same as the 30 days before"),
            "repository": (1, "down from 2 in the 30 days before"),
        }

    def test_leave_people_nobody_knows_out_of_the_people(self, member_user):
        _use(_run(member_user))
        _use(_run())
        _use()

        assert _tiles(_usage())["person"][0] == 1
        assert _tiles(_usage())["uses"][0] == 3


class TestCredit:
    def test_goes_to_the_person_and_the_trigger_type_of_the_run_that_made_the_use(self, member_user, admin_user):
        member_user.name = "Marta Silva"
        member_user.save()
        session = Session.objects.create(
            thread_id=str(uuid.uuid4()), origin=SessionOrigin.SCHEDULE, repo_id="daiv/api", user=admin_user
        )
        _use(_run(member_user, SessionOrigin.CHAT, session=session), days_ago=1)
        _use(_run(admin_user, SessionOrigin.MR_WEBHOOK, session=session), days_ago=40)

        recent, long = _ranked(_usage("7d")), _ranked(_usage("90d"))

        assert (recent["People"], recent["Started from"]) == ({"Marta Silva": 1}, {"Chat": 1})
        assert long["People"] == {"Marta Silva": 1, admin_user.email: 1}
        assert long["Started from"] == {"Chat": 1, "MR/PR Webhook": 1}

    def test_is_not_known_without_a_run_with_a_deleted_one_and_for_an_unlinked_mention(self):
        _use()
        _use(run_id=uuid.uuid4())
        _use(_run(trigger=SessionOrigin.ISSUE_WEBHOOK))

        ranked = _ranked(_usage())

        assert ranked["People"] == {"Not known": 3}
        assert ranked["Started from"] == {"Not known": 2, "Issue Webhook": 1}


class TestRankedLists:
    def test_hold_the_five_highest_and_total_the_rest(self, admin_client):
        for number, uses in enumerate((1, 2, 3, 3, 4, 5, 6)):
            for _ in range(uses):
                _use(repo=f"acme/{number}")

        [repositories] = [ranked for ranked in _usage().lists if ranked.title == "Repositories"]

        assert [(row.label, row.count) for row in repositories.rows] == [
            ("acme/6", 6),
            ("acme/5", 5),
            ("acme/4", 4),
            ("acme/2", 3),
            ("acme/3", 3),
        ]
        assert [row.share for row in repositories.rows] == [100, 83.3, 66.7, 50, 50]
        assert [_words(more) for more in _page(admin_client).select(".ranked-list__more")] == ["2 more · 3"]


class TestChart:
    @pytest.mark.parametrize(("period", "bars"), [("7d", 7), ("30d", 30)])
    def test_has_a_bar_a_day(self, period, bars):
        today = timezone.localdate()
        for days_ago in (0, 2, 2):
            _use(days_ago=days_ago)

        chart = _usage(period).bars

        assert len(chart) == bars
        assert all(bar.start == bar.end for bar in chart)
        assert {bar.end: bar.count for bar in chart if bar.count} == {today: 1, today - timedelta(days=2): 2}

    def test_has_a_bar_per_seven_days_the_last_ending_today_over_90(self):
        today = timezone.localdate()
        for days_ago in (0, 6, 7, 89, 90):
            _use(days_ago=days_ago)

        chart = _usage("90d").bars

        assert len(chart) == 13
        assert (chart[-1].start, chart[-1].end) == (today - timedelta(days=6), today)
        assert (chart[0].start, chart[0].end) == (today - timedelta(days=89), today - timedelta(days=84))
        assert [bar.count for bar in chart] == [1, *[0] * 10, 1, 2]

    def test_gives_its_figures_as_text_and_only_days_with_uses_take_the_focus(self, admin_client):
        for _ in range(2):
            _use(days_ago=1)

        page = _page(admin_client, f"{USAGE_URL}?period=7d")

        figures = [int(_words(cell)) for cell in page.select(".sr-only table td")]
        assert figures == [0, 0, 0, 0, 0, 2, 0]
        [focusable] = page.select(".usage-chart [tabindex]")
        day = _words(page.select(".sr-only tbody th")[5])
        assert focusable["aria-label"] == f"{day}: 2 uses"
        assert _words(focusable.select_one(".usage-chart__card")) == f"2 uses · {day}"


class TestRecentRuns:
    def test_are_one_row_a_run_by_latest_use_whatever_the_period(self, admin_client, member_user):
        first, second = _run(member_user, title="First"), _run(title="Second")
        _use(first, days_ago=100)
        _use(second, days_ago=50)
        _use(first, days_ago=40)
        _use(days_ago=1)
        _use(run_id=uuid.uuid4())

        rows = _page(admin_client).select(".session-row")

        assert [_words(row.select_one(".usage-run__title")) for row in rows] == ["First", "Second"]
        assert [_words(row.select_one(".usage-run__meta")) for row in rows] == [
            f"daiv/api · {member_user.email}",
            "daiv/api · Not known",
        ]
        assert [row.select_one("a")["href"] for row in rows] == [
            reverse("session_detail", kwargs={"thread_id": run.session_id}) + f"#run-{run.pk}"
            for run in (first, second)
        ]

    def test_are_the_latest_eight(self):
        runs = [_run() for _ in range(9)]
        for days_ago, run in enumerate(runs):
            _use(run, days_ago=days_ago)

        assert [row.run for row in _usage().recent_runs] == runs[:8]

    def test_are_left_out_when_no_use_has_a_known_run(self, admin_client):
        _use()

        assert "Recent runs" not in _words(_page(admin_client))

    @pytest.mark.parametrize(
        ("fields", "label", "edged"),
        [({}, "Failed", True), ({"cancel_requested_at": timezone.now()}, "Stopped", False)],
    )
    def test_one_that_was_stopped_reads_stopped_without_the_failed_edge(self, admin_client, fields, label, edged):
        run = _run(status=RunStatus.FAILED)
        Run.objects.filter(pk=run.pk).update(title="Review", **fields)
        _use(run)

        row = _page(admin_client).select_one(".session-row")

        assert row.select_one(".status-dot + .sr-only").get_text(strip=True) == label
        assert ("session-row--failed" in row["class"]) is edged

    def test_a_portuguese_reader_reads_the_time_day_first_and_machines_read_iso(self, admin_user, admin_client):
        use = _use(_run(), days_ago=1, at=time(14, 5))
        use.refresh_from_db()
        choose_language(admin_user, "pt")

        moment = _page(admin_client).select_one("main time[datetime]")

        local = timezone.localtime(use.created)
        assert moment["title"] == local.strftime("%d/%m/%Y, %H:%M")
        assert moment["datetime"] == local.isoformat()


class TestPage:
    def test_of_a_skill_no_run_used_says_so_in_place_of_the_figures(self, admin_client):
        page = _page(admin_client)

        assert _words(page.select_one(".empty-state")) == (
            "No run has used this skill yet Its uses, repositories and people show up here after the first one."
        )
        assert not page.select(".stat-tile, .usage-chart, nav[aria-label=Period]")

    def test_of_one_unused_in_the_period_shows_zeros_and_an_empty_chart(self, admin_client):
        _use(days_ago=60)

        page = _page(admin_client)

        assert [_words(value) for value in page.select(".stat-value")] == ["0", "0", "0", "1"]
        assert "use since it was added" in _words(page)
        assert len(page.select(".usage-chart__col")) == 30
        assert not page.select(".usage-chart__bar, .empty-state, .ranked-lists")

    def test_of_a_personal_skill_leaves_people_out(self, admin_client, member_user, personal):
        _use(_run(member_user), skill=personal)

        page = _page(admin_client, reverse("skills:usage", kwargs={"pk": personal.pk}))

        titles = [_words(title) for title in page.select(".ranked-lists h2")]
        assert titles == ["Started from", "Repositories"]
        assert [_words(tile).split()[1] for tile in page.select(".stat-tile")] == ["use", "repository", "use"]

    def test_counts_the_skills_of_one_name_apart(self, admin_client, member_user, other_user, upload):
        skills = [upload("release-notes", owner=member_user), upload("release-notes", owner=other_user)]
        skills.append(upload("release-notes"))
        for skill, uses in zip(skills, (2, 3, 4), strict=True):
            for _ in range(uses):
                _use(skill=skill)
        SkillInvocation.objects.create(
            name="release-notes", source="repo", repo_slug="daiv/api", thread_id=uuid.uuid4()
        )

        for skill, uses in zip(skills, (2, 3, 4), strict=True):
            usage = admin_client.get(reverse("skills:usage", kwargs={"pk": skill.pk})).context["usage"]
            assert (usage.total, usage.tiles[0].count) == (uses, uses)

    def test_runs_as_many_queries_whatever_was_used(self, admin_client):
        def queries() -> int:
            with CaptureQueriesContext(connection) as captured:
                _page(admin_client)
            return len(captured)

        def use_by(name: str) -> None:
            user = User.objects.create_user(name, f"{name}@x.test", "x")
            _use(_run(user, SessionOrigin.CHAT), repo=f"acme/{name}")

        use_by("one")
        queries()
        few = queries()
        for number in range(7):
            use_by(f"more-{number}")

        assert queries() == few

    def test_is_for_admins_only_and_hides_another_member_s_skill(self, client, member_user, other_user, upload):
        skill = upload("secret-notes", owner=member_user)
        client.force_login(other_user)

        assert client.get(USAGE_URL).status_code == 403
        hidden = client.get(reverse("skills:usage", kwargs={"pk": skill.pk}))
        assert hidden.status_code == 404
        assert "secret-notes" not in hidden.content.decode()
