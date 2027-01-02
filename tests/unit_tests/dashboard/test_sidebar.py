import json
import re
import uuid
from datetime import datetime, timedelta
from unittest.mock import AsyncMock, patch

from django.db import Error as DatabaseError
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone, translation
from django.utils.formats import date_format
from django.utils.html import escapejs

import pytest
from allauth.mfa.models import Authenticator
from bs4 import BeautifulSoup
from dashboard.sidebar import JOBS_LIMIT, SESSIONS_PAGE, Sidebar
from notifications.models import Notification
from notifications.needs_you import MAX_AGE, NeedsYou
from sessions.hydration import HydratedThread
from sessions.legs import NOT_RUN_CLOSED
from sessions.models import (
    MergeRequestOwnership,
    Run,
    RunStatus,
    Session,
    SessionOrigin,
    SessionRepository,
    SessionSubmodule,
)
from sessions.templatetags.session_tags import short_age

from accounts.models import APIKey, User
from codebase.authorization import runnable_repo_ids
from codebase.models import RepositoryCatalog, ServiceAccountRepository
from schedules.models import ScheduledJob
from tests.unit_tests.conftest import choose_language
from tests.unit_tests.dashboard.factories import (
    make_failing_schedule,
    make_firing,
    make_job,
    make_run,
    make_schedule,
    make_session,
    make_waiting,
)
from tests.unit_tests.test_template_comments import DAIV_DIR
from tests.unit_tests.translation_stub import catalog


@pytest.mark.django_db
class TestSidebarSmoke:
    @pytest.mark.parametrize(
        "url_name",
        [
            "dashboard",
            "session_list",
            "schedule_list",
            "sandbox_envs:list",
            "user_channels",
            "api_keys",
            "mfa_list_webauthn",
            "notifications:list",
        ],
    )
    def test_sidebar_present_on_every_section_root(self, member_client, url_name):
        response = member_client.get(reverse(url_name))
        assert response.status_code == 200
        assert b'data-testid="app-sidebar"' in response.content
        assert b'data-testid="app-user-menu"' in response.content
        assert b'data-testid="mobile-top-bar"' in response.content


@pytest.mark.django_db
class TestSidebarDocsLink:
    def test_links_the_user_docs(self, member_client):
        link = _sidebar(member_client).select_one('[data-testid="sidebar-docs-link"]')

        assert link["href"] == "https://docs.daivagent.com/latest/"
        assert (link["target"], link["rel"]) == ("_blank", ["noopener"])
        assert link.get_text(strip=True) == "Help & docs"

    def test_label_is_translated(self, member_client, member_user):
        choose_language(member_user, "pt")
        with catalog({"Help & docs": "Ajuda"}, code="pt"):
            link = _sidebar(member_client).select_one('[data-testid="sidebar-docs-link"]')

        assert link.get_text(strip=True) == "Ajuda"


@pytest.mark.django_db
class TestMobileTopBar:
    def test_opens_the_sidebar_sheet_and_shows_what_needs_you(self, member_client):
        content = member_client.get(reverse("dashboard")).content.decode()
        bar = content.split('data-testid="mobile-top-bar"', 1)[1].split("</header>", 1)[0]
        assert "md:hidden" in bar.split(">", 1)[0]
        assert '@click="mobileNavOpen = !mobileNavOpen"' in bar
        dots = {dot["x-show"]: dot["class"] for dot in BeautifulSoup(bar, "html.parser").select(".status-dot")}
        assert "bg-accent" in dots["$store.nav.needsYou > 0"]
        assert "bg-text-muted" in dots["$store.nav.needsYou === 0 && $store.nav.unread > 0"]

    def test_the_sheet_is_a_named_dialog_so_the_shortcuts_stand_down_over_it(self, member_client):
        sheet = _soup(member_client, "dashboard").select('[data-testid="app-sidebar"]')[1]
        panel = sheet.find_parent(attrs={"x-show": "mobileNavOpen"})

        assert (panel["role"], panel["aria-label"]) == ("dialog", "Navigation")
        assert not panel.has_attr("data-surface")
        assert not panel.has_attr("aria-modal")


@pytest.mark.django_db
class TestAccountMenu:
    @staticmethod
    def _menu(sidebar):
        return sidebar.select_one('[data-testid="app-user-menu"] .sidebar__account-menu')

    def test_the_email_menu_holds_help_and_sign_out(self, member_user, member_client):
        page = _soup(member_client, "dashboard")
        menu = self._menu(page.select_one("#app-sidebar"))

        assert menu.select_one("p").get_text() == member_user.email
        assert [item.get_text(strip=True) for item in menu.select(".account-menu__item")] == [
            "Help & docs",
            "API documentation",
            "Sign out",
        ]
        assert [link["href"] for link in menu.select("a.account-menu__item")] == [
            "https://docs.daivagent.com/latest/",
            reverse("api:openapi-view"),
        ]
        assert menu.select_one("form")["action"] == reverse("account_logout")
        assert menu.select_one("form")["data-signs-out"] == str(member_user.pk)
        assert page.select_one('script[src*="core/js/unsent-text"]')["data-user-id"] == str(member_user.pk)
        assert menu.select_one('[data-testid="build-info"]').find_next("form")

    def test_the_folded_sidebar_hides_nothing_of_the_menu(self, member_client):
        """The menu opens beside the rail at its full width, and the rail hides every `sidebar__collapsible`."""
        assert not self._menu(_sidebar(member_client)).select(".sidebar__collapsible")

    @pytest.mark.parametrize("url_name", ["dashboard", "user_channels", "api_keys", "mfa_list_webauthn"])
    def test_the_email_is_never_marked(self, member_client, url_name):
        menu = _sidebar(member_client, url_name).select_one('[data-testid="app-user-menu"]')

        assert menu.select_one(".sidebar__account")
        assert not menu.select(".sidebar__nav-item--active")


@pytest.mark.django_db
class TestNotificationsNavItem:
    def test_sidebar_links_to_notifications(self, member_client):
        content = member_client.get(reverse("dashboard")).content.decode()
        assert 'data-testid="nav-notifications"' in content
        assert reverse("notifications:list") in content

    def test_the_counts_are_seeded_by_the_server(self, member_user, member_client):
        """So no dot or number flashes in before the stream connects."""
        Notification.objects.create(
            recipient=member_user, event_type="schedule.finished", subject="n", body="b", link_url="/"
        )
        for _ in range(2):
            make_run(make_session(member_user), RunStatus.FAILED)

        content = member_client.get(reverse("dashboard")).content.decode()

        assert "unread_count: 1, needs_you_count: 2" in content

    def test_unread_updates_show_a_grey_dot_and_no_number_whatever_waits(self, member_user, member_client):
        make_run(make_session(member_user), RunStatus.FAILED)

        item = _sidebar(member_client).select_one('[data-testid="nav-notifications"]')

        dot = item.select_one('[data-testid="nav-updates-dot"]')
        rail = item.select_one(".sidebar__rail-only.status-dot")
        assert dot["x-show"] == rail["x-show"] == "$store.nav.unread > 0"
        assert "bg-text-muted" in dot["class"]
        assert "bg-text-muted" in rail["class"]
        assert (dot["role"], dot["aria-label"]) == ("img", "Unread updates")
        assert not item.select(".nav-badge, [x-text]")
        assert "needsYou" not in str(item)


@pytest.mark.django_db
class TestRunningSeed:
    """The rail's Sessions dot is bound to the `nav` store, so what the server controls is the
    seed handed to `$store.nav.start(...)` — the count itself is covered in test_context_processors.py."""

    def test_seeds_the_store_with_zero_when_nothing_is_running(self, member_client):
        response = member_client.get(reverse("dashboard"))
        assert "running_runs: 0" in response.content.decode()

    def test_seeds_the_running_count(self, member_user, member_client):
        session1 = Session.objects.create(
            thread_id=str(uuid.uuid4()), origin=SessionOrigin.UI_JOB, repo_id="daiv/api", user=member_user
        )
        session2 = Session.objects.create(
            thread_id=str(uuid.uuid4()), origin=SessionOrigin.UI_JOB, repo_id="daiv/api2", user=member_user
        )
        Run.objects.create(
            session=session1,
            status=RunStatus.RUNNING,
            trigger_type=SessionOrigin.UI_JOB,
            repo_id="daiv/api",
            user=member_user,
        )
        Run.objects.create(
            session=session2,
            status=RunStatus.RUNNING,
            trigger_type=SessionOrigin.UI_JOB,
            repo_id="daiv/api2",
            user=member_user,
        )
        response = member_client.get(reverse("dashboard"))
        content = response.content.decode()
        assert "running_runs: 2" in content


@pytest.mark.django_db
class TestNavActiveState:
    """Satisfies spec §5: for each section key, render a representative page and
    confirm the correct sidebar item carries the active CSS classes."""

    @pytest.mark.parametrize(
        "url_name,expected_section",
        [
            ("dashboard", "dashboard"),
            ("insights", "insights"),
            ("session_new_chat", "new_session"),
            ("session_list", "sessions"),
            ("schedule_list", "schedules"),
            ("sandbox_envs:list", "sandbox_envs"),
            ("user_channels", "channels"),
            ("api_keys", "api_keys"),
            ("mfa_list_webauthn", "passkeys"),
            ("preferences", "preferences"),
            ("artifact_list", "artifacts"),
            ("notifications:list", "notifications"),
        ],
    )
    def test_active_section_matches_url(self, admin_client, url_name, expected_section):
        response = admin_client.get(reverse(url_name))
        assert response.status_code == 200
        assert response.context["nav_active_section"] == expected_section

    def test_admin_only_sections_resolve_for_admin(self, admin_client):
        users_response = admin_client.get(reverse("user_list"))
        assert users_response.context["nav_active_section"] == "users"
        config_response = admin_client.get(reverse("site_configuration", kwargs={"group_key": "agent"}))
        assert config_response.context["nav_active_section"] == "configuration"


def _soup(client, url_name="session_list", **kwargs):
    response = client.get(reverse(url_name, kwargs=kwargs or None), follow=True)
    return BeautifulSoup(response.content.decode(), "html.parser")


def _sidebar(client, url_name="dashboard", **kwargs):
    """The persistent sidebar; the mobile sheet renders a second copy of the partial."""
    return _soup(client, url_name, **kwargs).select_one("#app-sidebar")


def _testids(sidebar, wanted) -> list[str]:
    return [node["data-testid"] for node in sidebar.select("[data-testid]") if node["data-testid"] in wanted]


def _assert_starts_on_settings(sidebar):
    assert sidebar["x-data"] == "sidebarMenus(true)"
    assert sidebar.select_one('[data-testid="nav-settings-back"]')


def _session_page(client, session):
    with patch(
        "sessions.page_state.ahydrate_thread", AsyncMock(return_value=HydratedThread([], False, None, None, None))
    ):
        return _sidebar(client, "session_detail", thread_id=session.thread_id)


NORMAL_ORDER = ["nav-new-session", "nav-home", "nav-notifications", "nav-artifacts", "sidebar-lists", "nav-settings"]


@pytest.mark.django_db
class TestSidebarOrder:
    def test_normal_mode_order(self, member_client):
        assert _testids(_sidebar(member_client), NORMAL_ORDER) == NORMAL_ORDER

    def test_home_links_the_dashboard(self, member_client):
        assert _sidebar(member_client).select_one('[data-testid="nav-home"]')["href"] == reverse("dashboard")

    def test_pages_that_left_the_top_level_are_gone(self, admin_client):
        main = _sidebar(admin_client).select_one('[data-testid="nav-main-panel"]')
        hrefs = {link["href"] for link in main.select("a[href]")}
        for url_name in ("insights", "user_list", "skills:list", "memory:list", "schedule_template_list"):
            assert reverse(url_name) not in hrefs

    def test_mobile_sheet_shows_the_same_rows(self, member_client):
        sheet = _soup(member_client, "dashboard").select('[data-testid="app-sidebar"]')[1]
        assert _testids(sheet, NORMAL_ORDER) == NORMAL_ORDER

    def test_the_lists_scroll(self, member_client):
        lists = _sidebar(member_client).select_one('[data-testid="sidebar-lists"]')
        assert lists.find_parent(attrs={"data-sidebar-scroll": True})


# Old enough that its state no longer lists the session under Needs you, which would take it out of Sessions.
NEEDS_YOU_NO_MORE = int(MAX_AGE / timedelta(minutes=1)) + 1


def _group(sidebar, testid):
    return sidebar.select_one(f'[data-testid="{testid}"]')


def _moment(at: datetime) -> str:
    return date_format(timezone.localtime(at), "DATETIME_FORMAT")


def _expiring_key(account, name="RT production", *, days) -> None:
    _, prefix, hashed = APIKey.objects.key_generator.generate()
    expires_at = timezone.now() + timedelta(days=days)
    APIKey.objects.create(user=account, name=name, prefix=prefix, hashed_key=hashed, expires_at=expires_at)


@pytest.mark.django_db
class TestSidebarSessionsGroup:
    def test_rows_link_their_sessions(self, member_user, member_client):
        session = make_session(member_user, title="Fix the login bug")

        (row,) = _sidebar(member_client).select('[data-testid="nav-session-row"]')

        assert row["href"] == reverse("session_detail", kwargs={"thread_id": session.thread_id})
        assert row["title"].startswith("Fix the login bug · ")
        assert row["data-row-key"] == f"s:{session.thread_id}"
        assert "Fix the login bug" in row.get_text()

    def test_untitled_session_says_generating_title(self, member_user, member_client):
        make_session(member_user, title="")

        (row,) = _sidebar(member_client).select('[data-testid="nav-session-row"]')

        assert "generating title…" in row.get_text()

    def test_running_session_shows_the_running_dot_and_no_word(self, member_user, member_client):
        make_run(make_session(member_user), RunStatus.RUNNING)

        (row,) = _sidebar(member_client).select('[data-testid="nav-session-row"]')

        assert row.select_one(".status-dot-running")
        assert row.select_one(".sr-only").get_text() == "Running"
        assert row.get_text(" ", strip=True) == "Running A session"

    def test_waiting_session_shows_the_diamond(self, member_user, member_client):
        make_run(make_session(member_user, minutes_ago=NEEDS_YOU_NO_MORE), RunStatus.WAITING_INPUT)

        (row,) = _sidebar(member_client).select('[data-testid="nav-session-row"]')

        assert row.select_one(".status-dot-waiting")

    @pytest.mark.parametrize("status", [RunStatus.SUCCESSFUL, RunStatus.QUEUED, None])
    def test_finished_session_has_no_dot(self, member_user, member_client, status):
        session = make_session(member_user)
        if status:
            make_run(session, status)

        (row,) = _sidebar(member_client).select('[data-testid="nav-session-row"]')

        assert not row.select(".status-dot")

    @pytest.mark.parametrize("repo_id", ["daiv/test", "acme/web"])
    def test_a_failed_row_says_failed(self, member_user, member_client, repo_id):
        """The word stays when every session is on one repository, whose line goes."""
        make_run(make_session(member_user, minutes_ago=NEEDS_YOU_NO_MORE), RunStatus.FAILED)
        make_session(member_user, minutes_ago=NEEDS_YOU_NO_MORE + 5, repo_id=repo_id)

        row = _sidebar(member_client).select_one('[data-testid="nav-session-row"]')

        failed = row.select_one('[data-testid="nav-session-failed"]')
        assert failed.get_text() == "Failed"
        assert bool(row.select('[data-testid="nav-session-repo"]')) is (repo_id != "daiv/test")
        assert not row.select(".status-dot, .sr-only")

    @pytest.mark.parametrize("fields", [{"cancel_requested_at": timezone.now()}, {"error_message": NOT_RUN_CLOSED}])
    def test_a_stopped_or_never_run_session_has_no_word_for_anyone(self, member_user, member_client, fields):
        make_run(make_session(member_user, minutes_ago=NEEDS_YOU_NO_MORE), RunStatus.FAILED, **fields)

        (row,) = _sidebar(member_client).select('[data-testid="nav-session-row"]')

        assert row.get_text(" ", strip=True) == "A session"

    def test_several_repositories_show_on_every_row_with_the_age(self, member_user, member_client):
        session = make_session(member_user, title="Fix the tests", repo_id="acme/api", minutes_ago=5)
        for position, repo_id in enumerate(("acme/web", "acme/docs"), start=1):
            SessionRepository.objects.create(session=session, position=position, repo_id=repo_id)
        SessionSubmodule.objects.create(
            session=session, root_repo_id="acme/api", parent_repo_id="acme/api", path="lib", repo_id="acme/lib"
        )
        make_session(member_user, title="Fix the tests", repo_id="acme/web", minutes_ago=60)

        rows = _sidebar(member_client).select('[data-testid="nav-session-row"]')

        repositories = [row.select_one('[data-testid="nav-session-repo"]').get_text(strip=True) for row in rows]
        assert repositories == ["acme/api+2", "acme/web"]
        age = rows[0].select_one('[data-testid="nav-session-age"]')
        assert (age.name, age.get_text()) == ("time", short_age(session.last_active_at))
        assert "data-age" in age.attrs
        assert datetime.fromisoformat(age["datetime"]) == session.last_active_at
        moment = date_format(timezone.localtime(session.last_active_at), "DATETIME_FORMAT")
        assert rows[0]["title"] == f"Fix the tests · acme/api, acme/web, acme/docs · {moment}"

    def test_a_portuguese_reader_reads_the_moment_by_portuguese_conventions(self, member_user, member_client):
        choose_language(member_user, "pt")
        session = make_session(member_user, title="Fix the tests", repo_id="acme/web")

        row = _sidebar(member_client).select_one('[data-testid="nav-session-row"]')

        with translation.override("pt"):
            moment = _moment(session.last_active_at)
        assert moment == timezone.localtime(session.last_active_at).strftime("%d/%m/%Y, %H:%M")
        assert row["title"].endswith(f" · {moment}")

    def test_ages_stand_still_while_a_run_keeps_them_current(self, member_user, member_client):
        """The run moves the activity without a refresh of the list, so a ticking age would count from a stale one."""
        make_run(make_session(member_user, title="Running", repo_id="acme/api"), RunStatus.RUNNING)
        make_job(make_session(member_user, title="Has a running job"), RunStatus.RUNNING, title="Running job")
        make_job(make_session(member_user, title="Done"), RunStatus.SUCCESSFUL, title="Done job")

        rows = _sidebar(member_client).select('[data-testid="nav-session-row"]')

        ticks = {
            row.select_one(".nav-row__title").get_text(): row.select_one("time").has_attr("data-age") for row in rows
        }
        assert ticks == {
            "Running": False,
            "Has a running job": False,
            "Running job": False,
            "Done": True,
            "Done job": True,
        }

    def test_the_page_carries_the_wordings_the_ages_tick_in(self, member_client):
        page = _soup(member_client, "dashboard")

        assert json.loads(page.select_one("script#age-formats").string)[1] == [3600, 60, "%(count)dm"]
        assert page.select('script[src$="core/js/sidebar-ages.js"]')

    def test_one_repository_hides_the_line_and_keeps_the_age_in_the_tooltip(self, member_user, member_client):
        session = make_session(member_user, minutes_ago=5)
        make_run(session, RunStatus.SUCCESSFUL)

        (row,) = _sidebar(member_client).select('[data-testid="nav-session-row"]')

        moment = date_format(timezone.localtime(session.last_active_at), "DATETIME_FORMAT")
        assert row["title"] == f"A session · daiv/test · {moment}"
        assert row.get_text(" ", strip=True) == "Done A session"

    def test_a_job_on_another_repository_brings_the_line_back_on_every_row(self, member_user, member_client):
        make_job(make_session(member_user), repo_id="acme/web")
        make_session(member_user)

        rows = _sidebar(member_client).select('[data-testid="nav-session-row"]')

        repositories = [row.select_one('[data-testid="nav-session-repo"]').get_text(strip=True) for row in rows]
        assert sorted(repositories) == ["acme/web", "daiv/test", "daiv/test"]

    def test_only_the_start_of_a_path_shortens(self, member_user, member_client):
        make_session(member_user, repo_id="company/team/backend/service-a")
        make_session(member_user, repo_id="api", minutes_ago=5)

        rows = _sidebar(member_client).select('[data-testid="nav-session-row"]')

        assert [
            (row.select_one(".nav-row__path-start").get_text(), row.select_one(".nav-row__path-end").get_text())
            for row in rows
        ] == [("company/team/backend", "/service-a"), ("", "api")]

    def test_session_without_runs_tells_screen_readers_nothing(self, member_user, member_client):
        make_session(member_user)

        (row,) = _sidebar(member_client).select('[data-testid="nav-session-row"]')

        assert not row.select(".sr-only")

    def test_merge_request_icon(self, member_user, member_client):
        session = make_session(member_user)
        Session.objects.filter(pk=session.pk).update(merge_request_iid=102)
        MergeRequestOwnership.objects.create(
            repo_id="daiv/test", merge_request_iid=102, source_branch="fix", merged=True, closed_at=timezone.now()
        )

        (row,) = _sidebar(member_client).select('[data-testid="nav-session-row"]')

        marker = row.select_one(".nav-row__mr")
        assert "nav-row__mr--merged" in marker["class"]
        assert marker["title"] == "!102 · Merged"
        assert marker.name != "a"

    def test_no_merge_request_no_icon(self, member_user, member_client):
        make_run(make_session(member_user), RunStatus.SUCCESSFUL)

        (row,) = _sidebar(member_client).select('[data-testid="nav-session-row"]')

        assert not row.select(".nav-row__mr")

    def test_viewed_session_row_is_active(self, member_user, member_client):
        viewed = make_session(member_user, minutes_ago=5)
        make_session(member_user)

        rows = _session_page(member_client, viewed).select('[data-testid="nav-session-row"]')

        assert ["nav-row--active" in row["class"] for row in rows] == [False, True]
        assert rows[1]["aria-current"] == "page"

    def test_show_more_only_when_there_is_more(self, member_user, member_client):
        for minutes_ago in range(SESSIONS_PAGE):
            make_session(member_user, minutes_ago=minutes_ago)
        assert not _sidebar(member_client).select('[data-testid="nav-sessions-more"]')

        make_session(member_user, minutes_ago=99)
        (more,) = _sidebar(member_client).select('[data-testid="nav-sessions-more"]')
        assert more["href"] == reverse("session_list")
        assert more["@click.prevent"] == f"$store.sidebarLists.more({SESSIONS_PAGE * 2})"
        assert more["data-row-key"] == "more"

    def test_show_more_at_the_cap_links_the_sessions_page(self, member_user, member_client, mocker):
        mocker.patch("dashboard.sidebar.SESSIONS_MAX", SESSIONS_PAGE)
        for minutes_ago in range(SESSIONS_PAGE + 1):
            make_session(member_user, minutes_ago=minutes_ago)

        (more,) = _sidebar(member_client).select('[data-testid="nav-sessions-more"]')

        assert more["href"] == reverse("session_list")
        assert not more.has_attr("@click.prevent")

    def test_empty_state_invites_a_session(self, member_client):
        group = _group(_sidebar(member_client), "nav-sessions-group")

        assert not group.select('[data-testid="nav-session-row"]')
        empty = group.select_one(".nav-empty")
        assert empty.get_text(" ", strip=True) == "No sessions yet. Start one"
        assert empty.select_one("a")["href"] == reverse("session_new_chat")

    def test_failed_read_says_so_instead_of_the_empty_states(self, member_client, mocker):
        mocker.patch.object(Sidebar, "lists", side_effect=DatabaseError("connection lost"))

        sidebar = _sidebar(member_client)

        sessions, schedules = (
            _group(sidebar, testid).select_one(".nav-empty") for testid in ("nav-sessions-group", "nav-scheduled-group")
        )
        assert sessions.get_text(strip=True) == "Couldn't load your sessions."
        assert schedules.get_text(strip=True) == "Couldn't load your schedules."
        assert not sidebar.select(".nav-empty__link")

    def test_lists_container_names_its_endpoint_and_viewed_session(self, member_user, member_client):
        session = make_session(member_user)

        on_home = _sidebar(member_client).select_one('[data-testid="sidebar-lists"]')
        on_session = _session_page(member_client, session).select_one('[data-testid="sidebar-lists"]')

        assert on_home["data-url"] == reverse("sidebar_lists")
        assert on_home["data-viewing"] == ""
        assert on_home["data-viewing-schedule"] == ""
        assert on_home["data-section"] == "dashboard"
        assert on_session["data-viewing"] == session.thread_id
        assert on_session["data-section"] == "sessions"


@pytest.mark.django_db
class TestSidebarJobs:
    def _fold(self, scope):
        """The fold's button, then the list it opens."""
        return scope.select_one('[data-testid="nav-jobs-toggle"]'), scope.select_one('[data-testid="nav-jobs"]')

    def test_the_fold_button_names_the_jobs_and_states(self, member_user, member_client):
        start = make_session(member_user)
        for status in (RunStatus.FAILED, RunStatus.RUNNING, RunStatus.RUNNING, *[RunStatus.SUCCESSFUL] * 3):
            make_job(start, status)

        button, fold = self._fold(_sidebar(member_client))

        assert button.get_text(" ", strip=True) == "6 jobs 1 failed 2 running"
        assert [state["class"] for state in button.select(".nav-jobs__state")] == [
            ["nav-jobs__state", "nav-jobs__state--fail"],
            ["nav-jobs__state"],
        ]
        assert (button.name, button["aria-expanded"]) == ("button", "false")
        assert fold.has_attr("x-cloak")
        assert len(fold.select('[data-testid="nav-session-row"]')) == 6

    def test_the_fold_is_bound_to_the_store(self, member_user, member_client):
        start = make_session(member_user)
        make_job(start)

        button, fold = self._fold(_sidebar(member_client))

        thread_id = escapejs(start.thread_id)
        assert button["data-row-key"] == f"jobs:{start.thread_id}"
        assert button["@click"] == f"$store.sidebarLists.toggleJobs('{thread_id}', false, $el)"
        assert button[":aria-expanded"] == f"$store.sidebarLists.jobsOpen('{thread_id}', false).toString()"
        assert fold["x-show"] == f"$store.sidebarLists.jobsOpen('{thread_id}', false)"

    def test_job_rows_have_their_own_menu_outside_the_parents_hover_area(self, member_user, member_client):
        start = make_session(member_user)
        for _ in range(2):
            make_job(start)

        sidebar = _sidebar(member_client)
        _, fold = self._fold(sidebar)

        assert not sidebar.select('.nav-session [data-testid="nav-jobs"]')
        assert len(fold.select('[data-testid="nav-session-menu"]')) == 2

    def test_more_jobs_open_the_starting_session(self, member_user, member_client):
        start = make_session(member_user)
        for _ in range(JOBS_LIMIT + 2):
            make_job(start)

        _, fold = self._fold(_sidebar(member_client))

        assert len(fold.select('[data-testid="nav-session-row"]')) == JOBS_LIMIT
        more = fold.select_one('[data-testid="nav-jobs-more"]')
        assert more.get_text(strip=True) == "2 more"
        assert more["href"] == reverse("session_detail", args=[start.thread_id])

    def test_no_jobs_no_fold(self, member_user, member_client):
        make_session(member_user)

        assert self._fold(_sidebar(member_client)) == (None, None)

    def test_a_viewed_job_is_marked_in_its_open_fold(self, member_user, member_client):
        start = make_session(member_user)
        job = make_job(start)

        sidebar = _session_page(member_client, job)
        button, fold = self._fold(sidebar)

        assert button["aria-expanded"] == "true"
        assert not fold.has_attr("x-cloak")
        (marked,) = sidebar.select(".nav-row--active")
        assert marked["href"] == reverse("session_detail", args=[job.thread_id])

    def test_a_job_with_no_listed_session_stays_on_the_sessions_page(self, member_user, admin_user, member_client):
        job = make_job(make_session(admin_user), user=member_user)

        page = _soup(member_client, "session_list")

        assert not page.select_one("#app-sidebar").select('[data-testid="nav-session-row"]')
        assert page.select_one("#app-sidebar").select_one(f'a[href^="{reverse("session_list")}"]')
        assert page.select_one("main").select_one(f'a[href="{reverse("session_detail", args=[job.thread_id])}"]')


@pytest.mark.django_db
class TestSidebarNeedsYouGroup:
    def _group(self, sidebar):
        return _group(sidebar, "nav-needs-you-group")

    def _items(self, scope) -> list:
        return scope.select('[data-testid="nav-needs-you-item"]')

    def test_nothing_waiting_draws_no_group(self, member_user, member_client):
        make_session(member_user)

        assert self._group(_sidebar(member_client)) is None

    def test_the_first_three_lead_the_lists_under_the_full_number(self, member_user, member_client):
        sessions = [make_waiting(member_user, title=f"Question {ago}", minutes_ago=ago) for ago in range(5)]

        sidebar = _sidebar(member_client)
        group = self._group(sidebar)

        assert sidebar.select_one('[data-testid="sidebar-lists"] section') is group
        assert group.select_one("h2").get_text(strip=True) == "Needs you"
        assert group.select_one('[data-testid="nav-needs-you-total"]').get_text(strip=True) == "5"
        assert [item["href"] for item in self._items(group)] == [
            reverse("session_detail", args=[session.thread_id]) for session in sessions[:3]
        ]
        more = group.select_one('[data-testid="nav-needs-you-more"]')
        assert (more.get_text(strip=True), more["href"]) == ("2 more", reverse("notifications:list"))

    def test_three_need_no_more(self, member_user, member_client):
        for _ in range(3):
            make_waiting(member_user)

        group = self._group(_sidebar(member_client))

        assert len(self._items(group)) == 3
        assert not group.select('[data-testid="nav-needs-you-more"]')

    def test_more_opens_the_tab_that_lists_what_the_sidebar_leaves_out(self, member_user, member_client):
        for _ in range(3):
            make_waiting(member_user)
        schedule = make_failing_schedule(member_user)

        more = self._group(_sidebar(member_client)).select_one('[data-testid="nav-needs-you-more"]')
        tab = BeautifulSoup(member_client.get(more["href"]).content, "html.parser").select_one("main")

        assert more.get_text(strip=True) == "1 more"
        assert tab.select_one(f'a[href="{reverse("schedule_detail", args=[schedule.pk])}"]')

    def test_a_session_item_says_what_happened_and_where(self, member_user, member_client):
        session = make_waiting(member_user, title="Migrate sign-in", repo_id="company/team/storefront")

        (item,) = self._items(_sidebar(member_client))

        assert "outcome--found" in item["class"]
        assert "icons/chat-bubble.svg" in str(item.select_one(".nav-row__lead--outcome"))
        assert item.select_one(".nav-row__title").get_text() == "Migrate sign-in"
        assert item.select_one(".outcome-label").get_text() == "Needs input"
        assert item.select_one(".nav-row__path-start").get_text() == "company/team"
        assert item.select_one(".nav-row__path-end").get_text() == "/storefront"
        assert item["title"] == f"Migrate sign-in · company/team/storefront · {_moment(session.last_active_at)}"
        assert not item.select("time, .nav-row__mr")

    def test_an_untitled_session_is_named_by_its_repository_once(self, member_user, member_client):
        session = make_waiting(member_user, title="", repo_id="acme/api")

        (item,) = self._items(_sidebar(member_client))

        assert item.get_text(" ", strip=True) == "acme/api Needs input"
        assert item["title"] == f"acme/api · {_moment(session.last_active_at)}"

    def test_a_schedule_item_says_why_and_opens_the_schedule(self, member_user, member_client):
        schedule = make_failing_schedule(member_user, name="Check licences")

        (item,) = self._items(_sidebar(member_client))

        reason = item.select_one('[data-testid="nav-needs-you-detail"]').get_text()
        assert reason == schedule.dispatch_error_message
        assert "truncate" in item.select_one('[data-testid="nav-needs-you-detail"]')["class"]
        assert item.get_text(" ", strip=True) == f"Check licences Can't run {reason}"
        assert item["title"] == f"Check licences · {reason} · {_moment(schedule.failing_since)}"
        assert item["href"] == reverse("schedule_detail", args=[schedule.pk])

    def test_a_service_accounts_items_carry_its_avatar_and_say_who_hears_them(
        self, admin_user, admin_client, service_account
    ):
        session = make_waiting(service_account, status=RunStatus.FAILED, title="Triage")
        User.objects.filter(pk=service_account.pk).update(
            default_agent_model="off:model-x", default_model_failing_since=timezone.now()
        )
        _expiring_key(service_account, days=3)

        items = {item.select_one(".outcome-label").get_text(): item for item in self._items(_sidebar(admin_client))}

        assert set(items) == {"Failed", "Can't run", "Key expiring"}
        for item in items.values():
            assert item.select_one(".avatar--service")["aria-label"] == "RT (service account)"
        assert items["Failed"]["title"] == f"Triage · daiv/test · {_moment(session.last_active_at)} · As admin"
        assert items["Can't run"]["title"].startswith("RT · Default model off:model-x is no longer available · since ")
        assert items["Key expiring"]["title"].endswith(" · in 3 days")

    def test_items_keep_their_repository_while_sessions_hides_its_own(self, member_user, member_client):
        make_waiting(member_user, repo_id="acme/api")
        make_session(member_user, repo_id="acme/api")

        sidebar = _sidebar(member_client)

        assert (
            self._items(sidebar)[0].select_one('[data-testid="nav-needs-you-detail"]').get_text(strip=True)
            == "acme/api"
        )
        assert not _group(sidebar, "nav-sessions-group").select('[data-testid="nav-session-repo"]')

    @pytest.mark.parametrize("runnable", [True, False])
    def test_only_a_session_item_has_the_menu_with_the_rights_it_has_in_sessions(
        self, member_user, member_client, runnable
    ):
        session = make_waiting(member_user)
        make_failing_schedule(member_user)

        with patch("dashboard.sidebar.runnable_repo_ids", return_value={session.repo_id} if runnable else set()):
            group = self._group(_sidebar(member_client))

        with_menu, without = (item.find_parent("li") for item in self._items(group))
        (menu,) = with_menu.select('[data-testid="nav-session-menu-items"]')
        assert "Copy link" in menu.get_text()
        assert bool(menu.select('[data-testid="nav-session-archive"]')) is runnable
        assert not without.select("button, [role=menu]")

    def test_a_waiting_sessions_jobs_fold_under_its_item(self, member_user, member_client):
        start = make_waiting(member_user)
        for _ in range(2):
            make_job(start, RunStatus.SUCCESSFUL)

        group = self._group(_sidebar(member_client))

        (entry,) = (item.find_parent("li") for item in self._items(group))
        jobs = entry.select('[data-testid="nav-jobs"] [data-testid="nav-session-row"]')
        assert entry.select_one('[data-testid="nav-jobs-toggle"]').get_text(" ", strip=True) == "2 jobs"
        assert len(jobs) == 2
        assert all(job.select_one('[data-testid="nav-session-repo"]') and job.select_one("time") for job in jobs)

    def test_a_row_keeps_its_key_and_state_when_it_enters_the_group(self, member_user, member_client):
        session = make_session(member_user)
        make_run(session, RunStatus.FAILED, merge_request_iid=7, merge_request_web_url="https://git/mr/7")
        read = {}
        for where, testid, items in (
            ("group", "nav-needs-you-item", NeedsYou(member_user).items()),
            ("sessions", "nav-session-row", []),
        ):
            with patch.object(NeedsYou, "items", return_value=items):
                row = _sidebar(member_client).select_one(f'[data-testid="{testid}"]')
            read[where] = (row["data-row-key"], row["data-row-state"])

        assert read["group"] == read["sessions"] == (f"s:{session.thread_id}", "FAILED|open")

    def test_two_keys_of_one_account_have_keys_of_their_own(self, admin_client, service_account):
        """A key repeated on the page would stop the whole glide."""
        _expiring_key(service_account, "RT production", days=3)
        _expiring_key(service_account, "RT staging", days=3)

        rows = self._items(_sidebar(admin_client))

        assert len({row["data-row-key"] for row in rows}) == 2
        assert {row["data-row-key"].split(":")[0] for row in rows} == {"n"}
        assert {row["data-row-state"] for row in rows} == {"key-expiring"}

    def test_an_item_whose_session_left_links_it_without_a_menu(self, member_user, member_client):
        session = make_waiting(member_user)
        items = NeedsYou(member_user).items()
        url = reverse("session_detail", args=[session.thread_id])
        session.delete()

        with patch.object(NeedsYou, "items", return_value=items):
            group = self._group(_sidebar(member_client))

        (item,) = self._items(group)
        assert item["href"] == url
        assert not group.select("button")

    def test_an_unreadable_needs_you_says_so_above_the_lists(self, member_user, member_client):
        session = make_session(member_user)
        schedule = make_schedule(member_user)

        with patch.object(NeedsYou, "items", side_effect=DatabaseError("connection lost")):
            sidebar = _sidebar(member_client, "artifact_list")

        group = self._group(sidebar)
        assert sidebar.select_one('[data-testid="sidebar-lists"] section') is group
        assert group.get_text(" ", strip=True) == "Needs you Couldn't load what needs you."
        assert sidebar.select_one('[data-testid="nav-session-row"]')["data-row-key"] == f"s:{session.thread_id}"
        assert sidebar.select_one('[data-testid="nav-schedule-row"]')["data-schedule"] == str(schedule.pk)

    def test_unreadable_lists_leave_the_items_and_their_number(self, member_user, member_client):
        for _ in range(4):
            make_waiting(member_user)

        with patch.object(Sidebar, "session_rows", side_effect=DatabaseError("connection lost")):
            sidebar = _sidebar(member_client)

        group = self._group(sidebar)
        assert len(self._items(group)) == 3
        assert group.select_one('[data-testid="nav-needs-you-total"]').get_text(strip=True) == "4"
        assert not group.select("button")
        assert [node.get_text(strip=True) for node in sidebar.select(".nav-empty")] == [
            "Couldn't load your sessions.",
            "Couldn't load your schedules.",
        ]

    def test_sessions_denies_having_any_only_while_the_group_shows_none(self, member_user, member_client):
        def empty_state():
            return _group(_sidebar(member_client), "nav-sessions-group").select_one(".nav-empty")

        make_failing_schedule(member_user)
        assert empty_state().get_text(" ", strip=True) == "No sessions yet. Start one"

        make_waiting(member_user)
        assert empty_state().get_text(" ", strip=True) == "No other sessions."

    def test_the_fragment_carries_the_group(self, member_user, member_client):
        make_waiting(member_user)

        fragment = BeautifulSoup(member_client.get(reverse("sidebar_lists")).content, "html.parser")

        assert len(self._items(self._group(fragment))) == 1


@pytest.mark.django_db
class TestSidebarHeadings:
    @pytest.mark.parametrize(
        ("testid", "url_name", "name", "title"),
        [
            ("nav-needs-you-heading", "notifications:list", "Needs you", "Open Needs you"),
            ("nav-sessions-heading", "session_list", "Sessions", "Open Sessions (/ to search)"),
            ("nav-scheduled-heading", "schedule_list", "Scheduled", "Open Scheduled"),
        ],
    )
    def test_each_opens_its_page_and_has_an_arrow_after_its_word(
        self, member_user, member_client, testid, url_name, name, title
    ):
        make_run(make_session(member_user), RunStatus.WAITING_INPUT)

        heading = _sidebar(member_client).select_one(f'[data-testid="{testid}"]')

        assert heading.parent.name == "h2"
        assert (heading.name, heading["href"], heading["title"]) == ("a", reverse(url_name), title)
        word, arrow = (node for node in heading.contents if str(node).strip())
        assert word.strip() == name
        assert "icons/chevron-right.svg" in arrow["style"]
        assert heading["data-row-key"] == testid
        assert member_client.get(heading["href"]).status_code == 200

    def test_only_the_sessions_heading_names_the_slash(self, member_user, member_client):
        make_run(make_session(member_user), RunStatus.WAITING_INPUT)

        keys = {
            heading["data-testid"]: heading.get("aria-keyshortcuts")
            for heading in _sidebar(member_client).select(".nav-group-title")
        }

        assert keys == {"nav-needs-you-heading": None, "nav-sessions-heading": "/", "nav-scheduled-heading": None}

    def test_nothing_sits_beside_them_but_the_number_of_needs_you(self, member_user, member_client):
        make_run(make_session(member_user), RunStatus.WAITING_INPUT)

        beside = [
            (row.select_one("h2 a")["data-testid"], [node.get("data-testid") for node in row.find_all(recursive=False)])
            for row in _sidebar(member_client).select(".nav-group-heading")
        ]

        assert beside == [
            ("nav-needs-you-heading", [None, "nav-needs-you-total"]),
            ("nav-sessions-heading", [None]),
            ("nav-scheduled-heading", [None]),
        ]

    def test_the_target_is_tall_enough_without_growing_the_heading(self):
        """`::before` is the marker's bar, so the target reaches out with `::after`."""
        css = (DAIV_DIR / "static_src" / "css" / "input.css").read_text()

        assert re.search(r"\.nav-group-title::after \{\s*@apply absolute [^;]*-inset-y-0\.5", css)


@pytest.mark.django_db
class TestOneMarker:
    """The full sidebar marks one place: the page with an entry, else the session, job or schedule run it shows, else
    the heading of the list that would hold it. The rail, which hides the lists, marks their icon."""

    def _marked(self, sidebar) -> list[str]:
        marked = sidebar.select(".sidebar__nav-item--active, .nav-row--active")
        return [item["href"] for item in marked if not item.find_parent(class_="sidebar__rail-only")]

    @pytest.mark.parametrize(
        "url_name", ["session_new_chat", "dashboard", "notifications:list", "artifact_list", "preferences"]
    )
    def test_a_page(self, member_user, member_client, url_name):
        make_job(make_session(member_user))

        assert self._marked(_sidebar(member_client, url_name)) == [reverse(url_name)]

    def _marked_on_the_rail(self, sidebar) -> list[str]:
        marked = sidebar.select(".sidebar__nav-item--active")
        return [item["data-testid"] for item in marked if not item.find_parent(class_="sidebar__collapsible")]

    @pytest.mark.parametrize(
        ("url_name", "heading", "icon"),
        [
            ("session_list", "nav-sessions-heading", "nav-rail-sessions"),
            ("schedule_list", "nav-scheduled-heading", "nav-rail-scheduled"),
            ("schedule_create", "nav-scheduled-heading", "nav-rail-scheduled"),
        ],
    )
    def test_a_lists_own_page_marks_its_heading(self, member_user, member_client, url_name, heading, icon):
        make_session(member_user)
        make_schedule(member_user)

        sidebar = _sidebar(member_client, url_name)

        marked = sidebar.select_one(f'[data-testid="{heading}"]')
        assert self._marked(sidebar) == [marked["href"]]
        assert {"sidebar__nav-item--active", "bg-surface-3", "text-text-strong"} <= set(marked["class"])
        assert self._marked_on_the_rail(sidebar) == [icon]

    @pytest.mark.parametrize("url_name", ["schedule_detail", "schedule_delete"])
    def test_a_schedules_page_marks_its_row_and_not_the_heading(self, member_user, member_client, url_name):
        viewed, _ = make_schedule(member_user), make_schedule(member_user)

        sidebar = _sidebar(member_client, url_name, pk=viewed.pk)

        assert self._marked(sidebar) == [reverse("schedule_detail", args=[viewed.pk])]
        (row,) = sidebar.select('[aria-current="page"]')
        assert row["data-testid"] == "nav-schedule-link"
        assert self._marked_on_the_rail(sidebar) == ["nav-rail-scheduled"]

    def test_a_schedule_with_no_row_marks_the_scheduled_heading(self, member_user, member_client):
        retired = make_schedule(member_user, is_enabled=False)
        make_schedule(member_user)

        sidebar = _sidebar(member_client, "schedule_detail", pk=retired.pk)

        assert self._marked(sidebar) == [reverse("schedule_list")]

    def test_a_live_refresh_keeps_the_mark(self, member_user, member_client):
        viewed, retired = make_schedule(member_user), make_schedule(member_user, is_enabled=False)

        for schedule in (viewed, retired):
            page = _sidebar(member_client, "schedule_detail", pk=schedule.pk)
            lists = page.select_one('[data-testid="sidebar-lists"]')
            query = {"section": lists["data-section"], "schedule": lists["data-viewing-schedule"]}
            fragment = BeautifulSoup(member_client.get(lists["data-url"], query).content, "html.parser")

            assert self._marked(fragment) == self._marked(page) != []

    def test_a_session_with_no_row_marks_the_sessions_heading(self, member_user, admin_user, admin_client):
        """An admin may open anybody's session; the sidebar lists only their own."""
        theirs = make_session(member_user)
        make_session(admin_user)

        sidebar = _session_page(admin_client, theirs)

        assert self._marked(sidebar) == [reverse("session_list")]
        assert self._marked_on_the_rail(sidebar) == ["nav-rail-sessions"]

    def test_the_notifications_page_marks_notifications_and_not_the_needs_you_heading(self, member_user, member_client):
        make_run(make_session(member_user), RunStatus.WAITING_INPUT)

        sidebar = _sidebar(member_client, "notifications:list")

        assert "sidebar__nav-item--active" not in sidebar.select_one('[data-testid="nav-needs-you-heading"]')["class"]
        assert [item["data-testid"] for item in sidebar.select(".sidebar__nav-item--active")] == ["nav-notifications"]

    def test_insights_marks_nothing(self, member_user, member_client):
        make_run(make_session(member_user), RunStatus.WAITING_INPUT)

        sidebar = _sidebar(member_client, "insights")

        assert not sidebar.select(".sidebar__nav-item--active, .nav-row--active")

    @pytest.mark.parametrize("viewed", ["session", "job", "run", "waiting", "waiting_job"])
    def test_a_session_however_it_is_listed(self, member_user, member_client, viewed):
        session, waiting = make_session(member_user), make_session(member_user)
        make_run(waiting, RunStatus.WAITING_INPUT)
        _, (run_session,) = make_firing(make_schedule(member_user), RunStatus.SUCCESSFUL)
        shown = {
            "session": session,
            "job": make_job(session),
            "run": run_session,
            "waiting": waiting,
            "waiting_job": make_job(waiting),
        }[viewed]

        sidebar = _session_page(member_client, shown)

        assert self._marked(sidebar) == [reverse("session_detail", args=[shown.thread_id])]
        (row,) = sidebar.select('[aria-current="page"]')
        assert "nav-row--active" in row["class"]
        in_group = bool(row.find_parent(attrs={"data-testid": "nav-needs-you-group"}))
        assert in_group is viewed.startswith("waiting")

    def test_a_schedules_waiting_session_lights_both_rows_that_stand_for_it(self, member_user, member_client):
        _, (session,) = make_firing(make_schedule(member_user), RunStatus.FAILED)

        marked = _session_page(member_client, session).select('[aria-current="page"]')

        assert [row["data-testid"] for row in marked] == ["nav-needs-you-item", "nav-firing-row"]

    def test_names_take_the_text_colour_and_run_dates_do_not(self, member_user, member_client):
        css = (DAIV_DIR / "static_src" / "css" / "input.css").read_text()
        make_job(make_session(member_user, title="Session"), title="Job")
        make_firing(make_schedule(member_user, name="Schedule"), RunStatus.SUCCESSFUL)

        sidebar = _sidebar(member_client)

        names = [name.get_text(strip=True) for name in sidebar.select(".nav-row__title")]
        assert names == ["Session", "Job", "Schedule"]
        assert re.search(r"\.nav-row__title \{\s*@apply [^;]*\btext-text;", css)
        assert sidebar.select('[data-testid="nav-firing-row"] .nav-row__date')
        (date_rule,) = re.findall(r"\.nav-row__date \{([^}]*)\}", css)
        assert "text-" not in date_rule
        assert "color" not in date_rule

    def test_rows_and_items_share_the_bar(self):
        css = (DAIV_DIR / "static_src" / "css" / "input.css").read_text()

        (bar,) = re.findall(r"([^{}]+)\{[^{}]*background: var\(--color-brand\);", css)
        assert {selector.strip() for selector in bar.split(",")} >= {
            ".sidebar__nav-item--active::before",
            ".nav-row--active::before",
        }


@pytest.mark.django_db
class TestSidebarSessionMenu:
    def _menu(self, client):
        (item,) = _sidebar(client).select('[data-testid="nav-session-menu-items"]')
        return item

    def _with_merge_request(self, user, url="https://git/mr/102"):
        session = make_session(user)
        make_run(session, RunStatus.SUCCESSFUL, merge_request_iid=102, merge_request_web_url=url)
        return session

    def test_menu_items_in_order(self, member_user, member_client):
        session = self._with_merge_request(member_user)
        session_url = reverse("session_detail", kwargs={"thread_id": session.thread_id})

        items = self._menu(member_client).select('[role="menuitem"]')

        assert [item.get_text(" ", strip=True) for item in items] == [
            "Open merge request !102",
            "Copy link",
            "Open in new tab",
            "Archive",
        ]
        assert (items[0]["href"], items[0]["target"]) == ("https://git/mr/102", "_blank")
        assert (items[2]["href"], items[2]["target"]) == (session_url, "_blank")

    def test_no_open_mr_item_without_url(self, member_user, member_client):
        self._with_merge_request(member_user, url="")

        texts = [item.get_text(strip=True) for item in self._menu(member_client).select('[role="menuitem"]')]

        assert texts == ["Copy link", "Open in new tab", "Archive"]

    def test_archive_hidden_without_run_access(self, member_user, member_client):
        make_session(member_user)

        with patch("dashboard.sidebar.runnable_repo_ids", return_value=set()):
            menu = self._menu(member_client)

        assert not menu.select('[data-testid="nav-session-archive"]')

    @pytest.mark.parametrize("listed", [False, True])
    def test_a_service_account_archives_only_on_a_repository_its_list_names(self, service_account, listed):
        session = make_session(service_account)
        RepositoryCatalog.objects.create(
            provider="gitlab",
            slug=session.repo_id,
            name="test",
            default_branch="main",
            html_url="https://example/daiv/test",
            synced_at=timezone.now(),
        )
        if listed:
            ServiceAccountRepository.objects.add(service_account, session.repo_id)

        with (
            patch("dashboard.sidebar.runnable_repo_ids", new=runnable_repo_ids),
            patch("codebase.authorization._enqueue_sync"),
        ):
            (row,), _ = Sidebar(service_account).session_rows()

        assert row.can_archive is listed

    def test_archive_asks_with_the_session_archive_url(self, member_user, member_client):
        session = make_session(member_user)

        (archive,) = self._menu(member_client).select('[data-testid="nav-session-archive"]')

        assert reverse("api:session_archive", kwargs={"thread_id": session.thread_id}) in archive["@click"]

    def test_archive_returns_focus_to_the_trigger(self, member_user, member_client):
        make_session(member_user)

        (archive,) = self._menu(member_client).select('[data-testid="nav-session-archive"]')

        assert archive["@click"].startswith("close(true);")

    def test_menu_button_is_not_inside_the_row_link(self, member_user, member_client):
        make_session(member_user)

        sidebar = _sidebar(member_client)

        (row,) = sidebar.select('[data-testid="nav-session-row"]')
        assert not row.select('[data-testid="nav-session-menu"]')
        (trigger,) = sidebar.select('[data-testid="nav-session-menu"]')
        assert trigger["aria-haspopup"] == "menu"

    def test_archive_dialog_rendered_once(self, member_user, member_client):
        make_session(member_user)

        page = _soup(member_client, "dashboard")

        (dialog,) = page.select('[data-testid="session-archive-dialog"]')
        assert dialog.select_one("h2").get_text(strip=True) == "Archive this session?"
        assert dialog.select_one('[data-testid="session-archive-confirm"]')


@pytest.mark.django_db
class TestSidebarScheduledGroup:
    def test_schedule_row_shows_name_and_next_run(self, member_user, member_client):
        schedule = make_schedule(member_user, name="Weekly dependency audit")
        ScheduledJob.objects.filter(pk=schedule.pk).update(next_run_at=timezone.now() + timedelta(hours=3, minutes=30))

        (row,) = _sidebar(member_client).select('[data-testid="nav-schedule-row"]')

        assert row["data-schedule"] == str(schedule.pk)
        assert row["data-starts-open"] == "false"
        assert "Weekly dependency audit" in row.get_text()
        assert "in 3h" in row.get_text()

    def test_failed_schedule_starts_open_with_its_state(self, member_user, member_client):
        make_firing(make_schedule(member_user), RunStatus.FAILED)

        (row,) = _sidebar(member_client).select('[data-testid="nav-schedule-row"]')
        (firing,) = row.select('[data-testid="nav-firing-row"]')

        assert row["data-starts-open"] == "true"
        assert row.select_one('[data-testid="nav-schedule-link"] .nav-row__meta').get_text(strip=True) == "Failed"
        assert not firing.find_parent("ul").has_attr("x-cloak")

    def test_firing_rows_are_keyed_by_their_batch(self, member_user, member_client):
        schedule = make_schedule(member_user)
        older, _ = make_firing(schedule, RunStatus.SUCCESSFUL, minutes_ago=60)
        newer, _ = make_firing(schedule, RunStatus.SUCCESSFUL)

        rows = _sidebar(member_client).select('[data-testid="nav-firing-row"]')

        assert [row["data-row-key"] for row in rows] == [f"f:{newer}", f"f:{older}"]

    def test_closed_schedule_keeps_its_firings_hidden_until_the_store_says(self, member_user, member_client):
        """Without JavaScript the server's default stands; `x-cloak` hides them until Alpine reads the user's choice."""
        make_firing(make_schedule(member_user), RunStatus.SUCCESSFUL)

        (firing,) = _sidebar(member_client).select('[data-testid="nav-firing-row"]')

        assert firing.find_parent("ul").has_attr("x-cloak")

    def test_the_arrow_is_a_button_outside_the_link_bound_to_the_store(self, member_user, member_client):
        schedule = make_schedule(member_user, name="Check <licences>")
        make_firing(schedule, RunStatus.FAILED)

        row = _sidebar(member_client).select_one('[data-testid="nav-schedule-row"]')
        toggle = row.select_one('[data-testid="nav-schedule-toggle"]')
        firings = row.select_one('[data-testid="nav-firing-row"]').find_parent("ul")

        assert (toggle.name, toggle["type"]) == ("button", "button")
        assert (toggle["aria-label"], toggle["title"]) == ("Latest runs of Check <licences>", "Show the latest runs")
        assert toggle.find_parent("a") is None
        assert toggle.find_next("a")["data-testid"] == "nav-schedule-link"
        assert toggle["data-row-key"] != toggle.find_next("a")["data-row-key"]
        assert toggle["@click"] == f"$store.sidebarLists.toggle({schedule.pk}, true)"
        assert toggle[":aria-expanded"] == f"$store.sidebarLists.isOpen({schedule.pk}, true).toString()"
        assert firings["x-show"] == f"$store.sidebarLists.isOpen({schedule.pk}, true)"

    def test_the_arrow_is_28px_square_over_the_start_of_its_row(self):
        css = (DAIV_DIR / "static_src" / "css" / "input.css").read_text()

        (toggle,) = re.findall(r"\.nav-schedule__toggle \{([^}]*)\}", css)
        assert {"absolute", "z-1", "h-7", "w-7"} <= set(re.split(r"[\s;]+", toggle))

    def test_the_name_opens_the_schedule_for_its_owner_and_the_runs_for_a_follower(
        self, member_user, admin_user, member_client
    ):
        own = make_schedule(member_user, name="Own")
        followed = make_schedule(admin_user, name="Followed")
        followed.subscribers.add(member_user)

        links = {
            link.select_one(".nav-row__title").get_text(): link
            for link in _sidebar(member_client).select('[data-testid="nav-schedule-link"]')
        }

        assert links["Own"]["href"] == reverse("schedule_detail", args=[own.pk])
        assert links["Followed"]["href"] == reverse("session_list") + f"?schedule={followed.pk}"
        assert (links["Own"]["title"], links["Own"]["data-row-key"]) == ("Open Own", f"j:{own.pk}")
        assert [member_client.get(link["href"]).status_code for link in links.values()] == [200, 200]

    def test_an_admin_opens_a_schedule_they_only_follow(self, member_user, admin_user, admin_client):
        schedule = make_schedule(member_user)
        schedule.subscribers.add(admin_user)

        link = _sidebar(admin_client).select_one('[data-testid="nav-schedule-link"]')

        assert link["href"] == reverse("schedule_detail", args=[schedule.pk])
        assert admin_client.get(link["href"]).status_code == 200

    @pytest.mark.parametrize(
        ("fields", "latest", "text", "dot"),
        [
            ({"failing_since": timezone.now()}, RunStatus.RUNNING, "Can't run", None),
            ({}, RunStatus.RUNNING, "Running", "status-dot-running"),
            ({"is_enabled": False, "last_run_at": timezone.now()}, RunStatus.FAILED, "Failed", "status-dot-failed"),
            ({"is_enabled": False, "last_run_at": timezone.now()}, RunStatus.SUCCESSFUL, "Paused", None),
            ({}, None, "", None),
        ],
    )
    def test_only_a_runs_state_has_a_dot_and_only_cant_run_is_red(
        self, member_user, member_client, fields, latest, text, dot
    ):
        schedule = make_schedule(member_user, **fields)
        if latest:
            make_firing(schedule, latest)

        link = _sidebar(member_client).select_one('[data-testid="nav-schedule-link"]')
        meta = link.select_one(".nav-row__meta")

        assert meta.get_text(strip=True) == link["data-row-state"] == text
        assert [[name for name in mark["class"] if name != "status-dot"] for mark in meta.select(".status-dot")] == (
            [[dot]] if dot else []
        )
        assert ("nav-row__meta--fail" in meta["class"]) is (text == "Can't run")

    def test_a_long_lived_instances_numbers_reach_the_scripts_whole(self, member_user, member_client):
        """`USE_THOUSAND_SEPARATOR` writes 1234 as "1,234", which a script reads as two arguments."""
        schedule = make_schedule(member_user, pk=1234)
        make_firing(schedule, RunStatus.SUCCESSFUL)

        sidebar = _sidebar(member_client, "schedule_detail", pk=1234)

        row = sidebar.select_one('[data-testid="nav-schedule-row"]')
        assert row["data-schedule"] == "1234"
        assert row.select_one("button")["@click"] == "$store.sidebarLists.toggle(1234, false)"
        assert row.select_one("ul")["x-show"] == "$store.sidebarLists.isOpen(1234, false)"
        assert row.select_one("a")["data-row-key"] == "j:1234"
        assert sidebar.select_one('[data-testid="sidebar-lists"]')["data-viewing-schedule"] == "1234"

    def test_multi_repo_firing_shows_the_count_and_links_the_batch(self, member_user, member_client):
        batch_id, _ = make_firing(make_schedule(member_user), RunStatus.SUCCESSFUL, RunStatus.SUCCESSFUL)

        (firing,) = _sidebar(member_client).select('[data-testid="nav-firing-row"]')

        assert firing["href"] == reverse("session_list") + f"?batch={batch_id}"
        assert "2 repos" in firing.get_text()
        assert "Done" in firing.get_text()

    def test_all_runs_links_the_schedule_filter(self, member_user, member_client):
        schedule = make_schedule(member_user)

        (all_runs,) = _sidebar(member_client).select('[data-testid="nav-schedule-all-runs"]')

        assert all_runs["href"] == reverse("session_list") + f"?schedule={schedule.pk}"

    def test_empty_state_links_schedule_create(self, member_client):
        group = _group(_sidebar(member_client), "nav-scheduled-group")

        assert not group.select('[data-testid="nav-schedule-row"]')
        assert group.select_one(f'a[href="{reverse("schedule_create")}"]')


@pytest.mark.django_db
class TestSidebarLiveLists:
    def test_the_store_script_is_loaded(self, member_client):
        assert "core/js/sidebar-lists.js" in member_client.get(reverse("dashboard")).content.decode()

    def test_fragment_is_the_lists_only(self, member_user, member_client):
        make_session(member_user)

        content = member_client.get(reverse("sidebar_lists")).content.decode()

        assert 'data-testid="nav-sessions-group"' in content
        assert 'data-testid="nav-session-row"' in content
        assert 'data-testid="app-sidebar"' not in content
        assert "<html" not in content

    def test_the_persistent_lists_remember_their_scroll(self, member_client):
        persistent, sheet = _soup(member_client, "dashboard").select("[data-sidebar-scroll]")

        assert persistent["@scroll.throttle.150ms"] == "$store.sidebarLists.saveScroll($el)"
        assert persistent["x-init"] == "$nextTick(() => $store.sidebarLists.restoreScroll($el))"
        assert not sheet.has_attr("x-init")

    def test_the_sessions_page_focuses_its_search_when_asked(self, member_client):
        field = _soup(member_client, "session_list").select_one("input#search")

        assert "location.hash === '#search'" in field["x-init"]
        assert "$el.focus()" in field["@hashchange.window"]


@pytest.mark.django_db
class TestSidebarRail:
    def test_the_folded_sidebar_runs_from_new_session_to_scheduled(self, member_client):
        """Needs you is in the markup throughout and shown only while something waits."""
        sidebar = _sidebar(member_client)

        items = [
            item["data-testid"]
            for item in sidebar.select('[data-testid="nav-main-panel"] a.sidebar__nav-item')
            if not item.find_parent(class_="sidebar__collapsible")
        ]

        assert items == [
            "nav-new-session",
            "nav-home",
            "nav-notifications",
            "nav-artifacts",
            "nav-rail-needs-you",
            "nav-rail-sessions",
            "nav-rail-scheduled",
        ]

    def test_lists_are_collapsible_and_rail_icons_are_rail_only(self, member_client):
        sidebar = _sidebar(member_client)

        assert sidebar.select_one('[data-testid="sidebar-lists"]').find_parent(class_="sidebar__collapsible")
        needs_you = sidebar.select_one('[data-testid="nav-rail-needs-you"]')
        sessions = sidebar.select_one('[data-testid="nav-rail-sessions"]')
        scheduled = sidebar.select_one('[data-testid="nav-rail-scheduled"]')
        for item in (needs_you, sessions, scheduled):
            assert item.find_parent(class_="sidebar__rail-only")
        assert sessions["href"] == reverse("session_list")
        assert scheduled["href"] == reverse("schedule_list")
        assert sessions.select_one('[x-show="$store.nav.running > 0"]')

    def test_the_rail_counts_what_needs_you_while_something_does(self, member_client):
        sidebar = _sidebar(member_client)
        needs_you = sidebar.select_one('[data-testid="nav-rail-needs-you"]')

        assert needs_you.find_previous("a", class_="sidebar__nav-item")["data-testid"] == "nav-artifacts"
        assert needs_you["href"] == reverse("notifications:list")
        assert needs_you["x-show"] == "$store.nav.needsYou > 0"
        assert needs_you.has_attr("x-cloak")
        assert needs_you[":title"] == "'Needs you: ' + $store.nav.needsYou"
        number = needs_you.select_one(".nav-badge")
        assert (number["x-text"], number["aria-hidden"]) == ("$store.nav.needsYou", "true")


@pytest.mark.django_db
class TestSidebarQueries:
    def test_both_copies_share_one_computation(self, member_client, mocker):
        spy = mocker.spy(Sidebar, "lists")

        member_client.get(reverse("dashboard"))

        assert spy.call_count == 1

    def test_query_count_does_not_grow_with_rows(self, member_user, member_client):
        """Both pages leave out sessions a newer job lifts, which takes the sidebar two more queries."""
        for minutes_ago in range(SESSIONS_PAGE * 2):
            make_job(make_session(member_user, minutes_ago=minutes_ago))
        member_client.get(reverse("artifact_list"))
        with CaptureQueriesContext(connection) as few:
            member_client.get(reverse("artifact_list"))

        for minutes_ago in range(SESSIONS_PAGE * 2, SESSIONS_PAGE * 4):
            session = make_session(member_user, minutes_ago=minutes_ago)
            for _ in range(3):
                make_job(session)
        with CaptureQueriesContext(connection) as many:
            member_client.get(reverse("artifact_list"))

        assert len(many) == len(few)

    def test_query_count_does_not_grow_with_what_needs_you(self, member_user, member_client):
        def waiting(count):
            for _ in range(count):
                session = make_session(member_user)
                make_run(session, RunStatus.WAITING_INPUT)
                for _ in range(2):
                    make_job(session, RunStatus.RUNNING)

        for minutes_ago in range(1, SESSIONS_PAGE * 2):
            make_job(make_session(member_user, minutes_ago=minutes_ago), minutes_ago=minutes_ago)
        waiting(1)
        member_client.get(reverse("artifact_list"))
        with CaptureQueriesContext(connection) as few:
            member_client.get(reverse("artifact_list"))
        waiting(11)
        with CaptureQueriesContext(connection) as many:
            member_client.get(reverse("artifact_list"))

        assert len(many) <= len(few) + 1


def _item_label(item) -> str:
    label = item.select_one(".sidebar__collapsible")
    return (label.find("span") or label).get_text(strip=True)


YOUR_SETTINGS = ["user_channels", "api_keys", "mfa_list_webauthn", "preferences"]
MEMBER_SETTINGS = [
    *YOUR_SETTINGS,
    "sandbox_envs:list",
    "mcp_connectors:list",
    "skills:list",
    "plugins:list",
    "memory:list",
]
ADMIN_SETTINGS = ["user_list", "site_configuration_index", "schedule_template_list"]
NORMAL_PAGES = ["dashboard", "session_list", "schedule_list", "insights", "artifact_list", "notifications:list"]
SETTINGS_ORDER = ["nav-settings-back", "nav-you-group", "nav-setup-group", "nav-admin-group", "nav-settings"]


@pytest.mark.django_db
class TestSidebarSettingsMode:
    @pytest.mark.parametrize("url_name", MEMBER_SETTINGS)
    def test_member_settings_pages_start_on_the_settings_menu(self, member_client, url_name):
        _assert_starts_on_settings(_sidebar(member_client, url_name))

    @pytest.mark.parametrize("url_name", ADMIN_SETTINGS)
    def test_admin_settings_pages_start_on_the_settings_menu(self, admin_client, url_name):
        _assert_starts_on_settings(_sidebar(admin_client, url_name))

    @pytest.mark.parametrize("url_name", NORMAL_PAGES)
    def test_other_pages_start_on_the_main_menu_with_settings_ready(self, member_client, url_name):
        sidebar = _sidebar(member_client, url_name)

        assert sidebar["x-data"] == "sidebarMenus(false)"
        assert sidebar.select_one('[data-testid="nav-sessions-group"]')
        assert sidebar.select_one('[data-testid="nav-settings-back"]')

    def test_the_hidden_menu_is_inert_and_slides_with_the_state(self, member_client):
        sidebar = _sidebar(member_client)

        assert sidebar.select_one('[data-testid="nav-panels"]')[":class"] == "{ 'nav-panels--settings': settings }"
        assert sidebar.select_one('[data-testid="nav-main-panel"]')["x-effect"] == "$el.inert = settings"
        assert sidebar.select_one('[data-testid="nav-settings-panel"]')["x-effect"] == "$el.inert = !settings"

    def test_menu_order(self, admin_client):
        assert _testids(_sidebar(admin_client, "sandbox_envs:list"), SETTINGS_ORDER) == SETTINGS_ORDER

    def test_mobile_sheet_shows_the_same_menu(self, admin_client):
        sheet = _soup(admin_client, "sandbox_envs:list").select('[data-testid="app-sidebar"]')[1]

        assert _testids(sheet, SETTINGS_ORDER) == SETTINGS_ORDER

    def test_you_comes_first_for_a_member_too(self, member_client):
        groups = [name for name in SETTINGS_ORDER if name != "nav-admin-group"]

        assert _testids(_sidebar(member_client, "user_channels"), SETTINGS_ORDER) == groups

    def test_you_lists_your_pages_preferences_last(self, member_client):
        group = _sidebar(member_client).select_one('[data-testid="nav-you-group"]')
        links = group.select("a.sidebar__nav-item")

        assert group.select_one(".sidebar__group-heading").get_text(strip=True) == "You"
        assert [link["href"] for link in links] == [reverse(url_name) for url_name in YOUR_SETTINGS]
        assert [(_item_label(link), link["title"]) for link in links] == [
            (label, label) for label in ("Notification channels", "API keys", "Passkeys", "Preferences")
        ]
        assert "icons/adjustments-horizontal.svg" in links[-1].select_one("span")["style"]

    @pytest.mark.parametrize("who", ["member", "admin"])
    @pytest.mark.parametrize(
        ("url_name", "takes_a_key"),
        [("mfa_index", False), ("mfa_add_webauthn", False), ("mfa_edit_webauthn", True), ("mfa_remove_webauthn", True)],
    )
    def test_every_passkey_page_opens_on_settings_and_marks_passkeys(self, request, who, url_name, takes_a_key):
        client, user = (request.getfixturevalue(f"{who}_{kind}") for kind in ("client", "user"))
        kwargs = {}
        if takes_a_key:
            data = {"name": "Laptop", "credential": {}}
            kwargs["pk"] = Authenticator.objects.create(user=user, type=Authenticator.Type.WEBAUTHN, data=data).pk

        with patch("accounts.adapter.AccountAdapter.is_reauthentication_required", return_value=False):
            sidebar = _sidebar(client, url_name, **kwargs)

        _assert_starts_on_settings(sidebar)
        assert [_item_label(item) for item in sidebar.select(".sidebar__nav-item--active")] == ["Passkeys"]

    def test_member_does_not_see_admin_group(self, member_client):
        assert not _sidebar(member_client, "sandbox_envs:list").select('[data-testid="nav-admin-group"]')

    def test_admin_settings_has_no_global_mcp_link(self, admin_client):
        menu = _sidebar(admin_client, "sandbox_envs:list").select_one('[data-testid="nav-settings-menu"]')

        assert "Global MCP servers" not in menu.get_text()
        assert not menu.select(f'a[href="{reverse("mcp_connectors:global_list")}"]')

    def test_admin_group_lists_its_three_pages(self, admin_client):
        group = _sidebar(admin_client, "sandbox_envs:list").select_one('[data-testid="nav-admin-group"]')

        assert [link["href"] for link in group.select("a.sidebar__nav-item")] == [
            reverse(url_name) for url_name in ADMIN_SETTINGS
        ]

    @pytest.mark.parametrize(
        ("url_name", "label"),
        [
            ("user_channels", "Notification channels"),
            ("api_keys", "API keys"),
            ("mfa_list_webauthn", "Passkeys"),
            ("sandbox_envs:list", "Sandbox environments"),
            ("mcp_connectors:list", "MCP servers"),
            ("memory:list", "Memory"),
            ("user_list", "Users"),
            ("site_configuration_index", "Configuration"),
            ("schedule_template_list", "Schedule templates"),
            ("skills:list", "Skills"),
        ],
    )
    def test_the_active_item_is_the_page_section(self, admin_client, url_name, label):
        menu = _sidebar(admin_client, url_name).select_one('[data-testid="nav-settings-menu"]')

        assert [_item_label(item) for item in menu.select(".sidebar__nav-item--active")] == [label]

    def test_the_cog_sits_beside_the_account_and_controls_its_copys_menu(self, member_client):
        for sidebar in _soup(member_client, "dashboard").select('[data-testid="app-sidebar"]'):
            cog = sidebar.select_one('[data-testid="nav-settings"]')
            assert cog.name == "button"
            assert cog["aria-label"]
            assert cog["@click"] == "showSettings(!settings)"
            assert cog[":aria-expanded"] == "settings.toString()"
            assert cog.find_parent(class_="sidebar__footer").select_one('[data-testid="app-user-menu"]')
            assert sidebar["x-id"] == "['nav-settings-panel']"
            assert cog[":aria-controls"] == sidebar.select_one('[data-testid="nav-settings-panel"]')[":id"]

    def test_agent_setup_items_say_what_they_are_for(self, member_client):
        group = _sidebar(member_client, "sandbox_envs:list").select_one('[data-testid="nav-setup-group"]')
        described = group.select(".sidebar__nav-item--described")

        assert [_item_label(item) for item in described] == [
            "Sandbox environments",
            "MCP servers",
            "Skills",
            "Plugins",
            "Memory",
        ]
        for item in described:
            description = item.select_one('[data-testid="nav-description"]').get_text(strip=True)
            assert description
            # The rail hides the description, so the tooltip has to carry it.
            assert item["title"] == f"{_item_label(item)}: {description}"

    def test_agent_setup_heading_says_it_is_optional(self, member_client):
        group = _sidebar(member_client, "sandbox_envs:list").select_one('[data-testid="nav-setup-group"]')
        heading = group.select_one(".sidebar__group-heading")

        assert "Optional" in heading.get_text()
        assert heading["title"].startswith("Optional")

    def test_back_slides_settings_out_without_leaving_the_page(self, member_client):
        back = _sidebar(member_client, "sandbox_envs:list").select_one('[data-testid="nav-settings-back"]')

        assert back.name == "button"
        assert back["@click"] == "showSettings(false)"
        assert back["title"]

    def test_back_counts_what_needs_you_while_settings_covers_the_group(self, member_client):
        back = _sidebar(member_client, "sandbox_envs:list").select_one('[data-testid="nav-settings-back"]')

        number = back.select_one('[data-testid="nav-back-needs-you"]')
        assert number["x-show"] == "$store.nav.needsYou > 0"
        assert number.has_attr("x-cloak")
        assert number.select_one(".sr-only").get_text() == "Needs you"
        assert number.select_one('[x-text="$store.nav.needsYou"]')
        assert back.select_one(".sidebar__rail-only.sr-only").get_text() == "Back"

    def test_settings_pages_keep_the_lists_behind_settings_for_back(self, member_client):
        main = _sidebar(member_client, "sandbox_envs:list").select_one('[data-testid="nav-main-panel"]')

        assert main.select_one('[data-testid="nav-sessions-group"]')
        assert main.select_one('[data-testid="nav-scheduled-group"]')

    def test_every_page_stays_reachable(self, admin_client):
        reachable = {link["href"] for link in _sidebar(admin_client).select("a[href]")}
        pages = [
            "session_new_chat",
            "notifications:list",
            "artifact_list",
            "session_list",
            "schedule_list",
            "api:openapi-view",
            *MEMBER_SETTINGS,
            *ADMIN_SETTINGS,
        ]

        assert [url_name for url_name in pages if reverse(url_name) not in reachable] == []

    def test_insights_stays_reachable_from_home(self, admin_client):
        assert _soup(admin_client, "dashboard").select_one("main").select_one(f'a[href="{reverse("insights")}"]')


@pytest.mark.django_db
class TestHome:
    def test_leaves_artifacts_to_the_sidebar(self, member_client):
        main = _soup(member_client, "dashboard").select_one("main")

        assert not main.select_one(f'a[href="{reverse("artifact_list")}"]')


@pytest.mark.django_db
class TestNewSession:
    def _rows(self, page) -> list:
        """The row in the sidebar, which the full and the folded one share, and in the phone's sheet."""
        return page.select('[data-testid="nav-new-session"]')

    def test_the_first_row_opens_the_composer_and_says_its_key(self, member_client):
        page = _soup(member_client, "dashboard")

        for row, panel in zip(self._rows(page), page.select('[data-testid="nav-main-panel"]'), strict=True):
            assert row is panel.select_one("a, button")
            assert row["href"] == reverse("session_new_chat")
            assert (row["title"], row["aria-keyshortcuts"]) == ("New session (n)", "n")
            key = row.select_one("kbd")
            assert (key.get_text(), key["aria-hidden"]) == ("n", "true")
            assert "sidebar__collapsible" in key["class"]
            assert "nav-new-session" in row["class"]
            assert not row.find_parent(class_="sidebar__rail-only")

    @pytest.mark.parametrize("query", ["", "?mode=handoff"])
    def test_its_page_marks_it_and_not_sessions(self, member_client, query):
        page = BeautifulSoup(member_client.get(reverse("session_new_chat") + query).content, "html.parser")

        marked = page.select_one("#app-sidebar").select(".sidebar__nav-item--active")

        assert [item["data-testid"] for item in marked] == ["nav-new-session"]

    def test_its_label_and_icon_are_teal_even_while_it_is_marked(self):
        """The marked state sets a text colour on the row itself, so the teal is on what the row holds."""
        css = (DAIV_DIR / "static_src" / "css" / "input.css").read_text()

        assert re.search(r"\.nav-new-session > :not\(kbd\) \{\s*@apply [^;]*\btext-accent\b", css)

    @pytest.mark.parametrize("place", ["sidebar", "top_bar", "sessions_page", "empty_sessions_page"])
    def test_it_is_called_new_session_everywhere(self, member_user, member_client, place):
        if place == "sessions_page":
            make_session(member_user)
        page = _soup(member_client, "session_list" if place.endswith("sessions_page") else "dashboard")
        scope = {
            "sidebar": page.select_one("#app-sidebar"),
            "top_bar": page.select_one('[data-testid="mobile-top-bar"]'),
        }.get(place, page.select_one("main"))

        links = scope.select(f'a[href="{reverse("session_new_chat")}"]')
        names = {link.get("aria-label") or link.get_text(" ", strip=True) for link in links}

        assert names == ({"New session n", "Start one"} if place == "sidebar" else {"New session"})
        assert len(links) == (1 if place in ("top_bar", "sessions_page") else 2)

    def test_the_sidebar_starts_a_session_from_no_heading(self, member_user, member_client):
        make_session(member_user)

        links = _sidebar(member_client).select(f'a[href="{reverse("session_new_chat")}"]')

        assert [link["data-testid"] for link in links] == ["nav-new-session"]


@pytest.mark.django_db
class TestCollapseToggle:
    def test_sits_by_the_brand_and_controls_the_sidebar(self, member_client):
        soup = _soup(member_client)
        toggle = soup.select_one('[data-testid="sidebar-toggle"]')
        assert toggle.name == "button"
        assert toggle["type"] == "button"
        assert "sidebar__brand" in toggle.parent["class"]
        assert toggle["aria-controls"] == "app-sidebar"
        assert soup.select_one("#app-sidebar")["data-testid"] == "app-sidebar"
        assert toggle["@click"] == "$store.sidebar.toggle()"

    def test_reports_its_state_and_starts_expanded(self, member_client):
        toggle = _soup(member_client).select_one('[data-testid="sidebar-toggle"]')
        assert toggle["aria-expanded"] == "true"
        assert toggle[":aria-expanded"] == "(!$store.sidebar.rail).toString()"
        assert toggle["aria-keyshortcuts"] == "["

    def test_names_the_action_for_each_state(self, member_client):
        """The rail tier swaps which name is rendered, so the accessible name is right
        before Alpine boots as well."""
        toggle = _soup(member_client).select_one('[data-testid="sidebar-toggle"]')
        assert toggle.select_one(".sidebar__collapsible.sr-only").get_text() == "Collapse sidebar"
        assert toggle.select_one(".sidebar__rail-only.sr-only").get_text() == "Expand sidebar"
        assert "Expand sidebar" in toggle[":title"]
        assert toggle.select_one(".sidebar__toggle-icon")

    def test_only_shown_from_lg_up(self, member_client):
        classes = _soup(member_client).select_one('[data-testid="sidebar-toggle"]')["class"]
        assert {"hidden", "lg:inline-flex"} <= set(classes)

    def test_label_is_translated(self, member_client, member_user):
        choose_language(member_user, "pt")
        with catalog(
            {"Collapse sidebar": "Recolher barra lateral", "Expand sidebar": "Expandir barra lateral"}, code="pt"
        ):
            toggle = _soup(member_client, "dashboard").select_one('[data-testid="sidebar-toggle"]')
        assert toggle.select_one(".sidebar__collapsible").get_text() == "Recolher barra lateral"
        assert "Expandir barra lateral" in toggle[":title"]

    def test_the_mobile_sheet_has_no_toggle_or_duplicate_id(self, member_client):
        soup = _soup(member_client)
        assert len(soup.select('[data-testid="app-sidebar"]')) == 2
        assert len(soup.select("#app-sidebar")) == 1
        assert len(soup.select('[data-testid="sidebar-toggle"]')) == 1

    def test_only_the_persistent_sidebar_has_a_resize_edge(self, member_client):
        soup = _soup(member_client)
        edges = soup.select('[data-testid="sidebar-resize"]')
        assert len(edges) == 1
        assert edges[0].find_parent(id="app-sidebar")
        assert (edges[0]["role"], edges[0]["tabindex"], edges[0]["aria-controls"]) == ("separator", "0", "app-sidebar")

    def test_the_resize_edge_measures_its_values_as_it_renders(self, member_client):
        edge = _soup(member_client).select_one('[data-testid="sidebar-resize"]')
        assert "$store.sidebar.measure()" in edge["x-init"]
        assert edge[":aria-valuenow"] == "$store.sidebar.width"

    def test_the_shortcut_and_store_are_wired_into_the_shell(self, member_client):
        content = member_client.get(reverse("dashboard")).content.decode()
        assert "core/js/sidebar.js" in content
        assert '@keydown.window="$store.sidebar.onKey($event)"' in content

    @pytest.mark.parametrize("url_name", ["dashboard", "sandbox_envs:list"])
    def test_every_rail_icon_keeps_a_name_and_tooltip(self, admin_client, url_name):
        """The rail hides each label, so the `title` is what names the icon and shows on hover."""
        sidebar = _soup(admin_client, url_name).select_one("#app-sidebar")
        links = sidebar.select(".sidebar__nav-item, .nav-cog")
        untitled = [str(link)[:80] for link in links if not link.get("title", "").strip()]
        assert len(links) >= 18
        assert not untitled
